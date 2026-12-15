"""
Orthanc Python plugin: filtered trigger and retention sweep.

Filtering happens in two places:
  - On arrival: instances whose modality is not in ROUTING_RULES are silently discarded
    before Orthanc stores them (the sender still sees a successful transfer).
  - On stable series: as a fallback, any series that got past the arrival filter with an
    unwanted modality is deleted.

Fires per series rather than per study, once a series has had no new instances for
StableAge seconds (Orthanc config, default 60). This lets a planning CT be sent and
processed without waiting for the cone-beam CTs that belong to the same study.

For each stable series with a wanted modality, POST the same set of DICOM header values
Conquest's trigger.lua used to send, plus the AE title of the sending node, to the backend's
/api/orthanc/handle_trigger endpoint, so it can pull the series over Orthanc's REST API and
enqueue the appropriate spine/segment/register jobs.

POSTs are made by a single background worker thread, in the order series became stable,
so a slow backend does not block Orthanc's change callback. Triggers still queued when
Orthanc stops are lost.

Also runs the retention sweeper: series whose sending node (RemoteAET) has a retention period
in RETENTION_RULES are deleted once they're older than it. Series with 0 days' retention are
deleted by the backend as soon as their pipeline finishes (see backend abcTK/orthanc_client.py).
"""
import datetime
import json
import os
import queue
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request

import orthanc

BACKEND_URL = "https://backend:5001/api/orthanc/handle_trigger"

# Seconds to wait for the backend, applied to connecting and to each read. Stops a hung
# request from stalling every trigger queued behind it on the worker thread.
BACKEND_TIMEOUT = 30

# ssl/cert.crt has no Subject Alternative Name, so strict verification against it always
# fails regardless of hostname - every other internal service-to-service call in this
# codebase already disables verification for that reason (e.g. the backend's own calls to
# Orthanc in abcTK/orthanc_client.py), matched here for consistency.
_UNVERIFIED_SSL = ssl.create_default_context()
_UNVERIFIED_SSL.check_hostname = False
_UNVERIFIED_SSL.verify_mode = ssl.CERT_NONE

# Routing rules to follow: only series with a modality listed in modalitiesToSend are
# kept and sent to the backend. Everything else is discarded or deleted.
ROUTING_RULES = [
    {
        "modalitiesToSend": ["MR", "CT", "RTSTRUCT", "REG"]
    }
]

# Same lookup as backend abcTK/orthanc_client.py::retention_days - duplicated since this
# container can't import backend code.
RETENTION_RULES = json.loads(os.environ.get("RETENTION_RULES") or "{}")
RETENTION_DEFAULT_DAYS = float(os.environ.get("RETENTION_DEFAULT_DAYS") or 0)
SWEEP_INTERVAL_SECONDS = float(os.environ.get("RETENTION_SWEEP_INTERVAL_SECONDS") or 3600)

# Sentinel put on the queue to tell the worker thread to exit.
_STOP = object()

_trigger_queue = queue.Queue()
_worker = None
_stop_sweeper = threading.Event()


#* ===================== FILTER =====================

def modalities_to_keep():
    modalities = set()
    for rule in ROUTING_RULES:
        modalities.update(rule.get("modalitiesToSend", []))
    return modalities


def on_received_instance(received_dicom, origin):
    """Discard instances of modalities we don't process before they are stored."""
    try:
        instance = orthanc.CreateDicomInstance(received_dicom)
        modality = json.loads(instance.GetInstanceSimplifiedJson()).get("Modality", "")
    except Exception as e:
        # If we can't read the modality, keep the instance; the stable-series
        # fallback will still delete it if it turns out to be unwanted.
        orthanc.LogError(f"Could not read modality of received instance, keeping it: {e}")
        return orthanc.ReceivedInstanceAction.KEEP_AS_IS, None

    if modality in modalities_to_keep():
        return orthanc.ReceivedInstanceAction.KEEP_AS_IS, None

    orthanc.LogWarning(f"We don't care about {modality} - discarding received instance")
    return orthanc.ReceivedInstanceAction.DISCARD, None


#* ===================== TRIGGER =====================

def get_remote_aet(instance_id):
    # Instances uploaded over REST (rather than C-STORE) have no RemoteAET
    try:
        return orthanc.RestApiGet(f"/instances/{instance_id}/metadata/RemoteAET").decode().strip()
    except orthanc.OrthancException:
        return ""


def post_trigger(series, study, patient_id):
    instance_id = series["Instances"][0]
    instance_tags = json.loads(orthanc.RestApiGet(f"/instances/{instance_id}/simplified-tags"))
    manufacturer_model_name = instance_tags.get("ManufacturerModelName", "")

    params = {
        "series_uid": series["MainDicomTags"]["SeriesInstanceUID"],
        "study_uid": study["MainDicomTags"]["StudyInstanceUID"],
        "patient_id": patient_id,
        "modality": series["MainDicomTags"]["Modality"],
        "manufacturer_model_name": manufacturer_model_name,
        "orthanc_series_id": series["ID"],
        "remote_aet": get_remote_aet(instance_id),
    }
    orthanc.LogWarning(f"Stable series trigger firing: {params}")

    # Uses the standard library rather than requests, which the stock Orthanc image doesn't
    # include. Params go in the query string with an empty body.
    url = f"{BACKEND_URL}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(request, context=_UNVERIFIED_SSL, timeout=BACKEND_TIMEOUT):
            pass
    except urllib.error.HTTPError as e:
        # Non-2xx reply: the backend received the trigger but reported a problem.
        body = e.read().decode("utf-8", errors="replace")
        orthanc.LogError(f"handle_trigger call failed ({e.code}): {body}")


def handle_stable_series(series_id):
    series = json.loads(orthanc.RestApiGet(f"/series/{series_id}"))
    modality = series.get("MainDicomTags", {}).get("Modality", "")

    if modality not in modalities_to_keep():
        # Fallback: the arrival filter should already have discarded these.
        orthanc.LogWarning(f"We don't care about {modality} - DELETE series {series_id}!")
        orthanc.RestApiDelete(f"/series/{series_id}")
        return

    study = json.loads(orthanc.RestApiGet(f"/series/{series_id}/study"))
    patient_id = study["PatientMainDicomTags"]["PatientID"]
    post_trigger(series, study, patient_id)


def worker_loop():
    while True:
        series_id = _trigger_queue.get()
        if series_id is _STOP:
            return
        try:
            handle_stable_series(series_id)
        except Exception as e:
            orthanc.LogError(f"Exception handling stable series {series_id}: {e}")


def start_worker():
    global _worker
    _worker = threading.Thread(target=worker_loop, name="filtered-trigger-worker", daemon=True)
    _worker.start()


def stop_worker():
    if _worker is None:
        return
    pending = _trigger_queue.qsize()
    if pending:
        orthanc.LogWarning(f"Orthanc stopping with {pending} trigger(s) still queued; they will be lost")
    _trigger_queue.put(_STOP)
    _worker.join(timeout=5)


#* ===================== RETENTION =====================

def retention_days(remote_aet):
    return float(RETENTION_RULES.get((remote_aet or "").strip(), RETENTION_DEFAULT_DAYS))


def sweep_expired_series():
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)  # LastUpdate is UTC
    all_series = json.loads(orthanc.RestApiPost("/tools/find", json.dumps({"Level": "Series", "Query": {}, "Expand": True})))
    for series in all_series:
        if not series.get("Instances"):
            continue
        remote_aet = get_remote_aet(series["Instances"][0])
        days = retention_days(remote_aet)
        if days == 0:
            continue  # Deleted by the backend once processed

        last_update = datetime.datetime.strptime(series["LastUpdate"], "%Y%m%dT%H%M%S")
        if now - last_update > datetime.timedelta(days=days):
            orthanc.LogWarning(f"Retention: deleting series {series['ID']} from {remote_aet or 'unknown sender'} "
                               f"(last updated {last_update}, retention {days} days)")
            orthanc.RestApiDelete(f"/series/{series['ID']}")


def sweeper_loop():
    while not _stop_sweeper.wait(SWEEP_INTERVAL_SECONDS):
        try:
            sweep_expired_series()
        except Exception as e:
            orthanc.LogError(f"Retention sweep failed: {e}")


#* ===================== CALLBACKS =====================

def on_change(change_type, level, resource_id):
    if change_type == orthanc.ChangeType.ORTHANC_STARTED:
        start_worker()
        threading.Thread(target=sweeper_loop, name="retention-sweeper", daemon=True).start()
    elif change_type == orthanc.ChangeType.ORTHANC_STOPPED:
        _stop_sweeper.set()
        stop_worker()
    elif change_type == orthanc.ChangeType.STABLE_SERIES:
        # Only enqueue here; Orthanc runs change callbacks on a single thread, so the
        # REST lookups and backend POST happen on the worker thread instead.
        _trigger_queue.put(resource_id)


orthanc.RegisterReceivedInstanceCallback(on_received_instance)
orthanc.RegisterOnChangeCallback(on_change)
