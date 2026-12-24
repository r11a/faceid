"""Which platform FaceID runs on.

Unset (the Home Assistant add-on and every existing install): behaviour is unchanged.
FACEID_EDITION=standalone: FaceID runs next to Access1 standalone on its own server
(Docker, no Supervisor); the Access1 browser login protects the UI.
"""
import os


def standalone() -> bool:
    return os.environ.get("FACEID_EDITION", "") == "standalone"


def external_recorder() -> bool:
    """An external NVR records and no Frigate or MQTT broker runs on this server
    (installer profile `--nvr external`). FaceID's own wake-up is the only trigger."""
    return standalone() and os.environ.get("FACEID_RECORDER", "") == "external"


# The application version stays the shared add-on version (app.VERSION); this label
# names the standalone package built on it.
STANDALONE_BUILD = "7.10.3-s6.0"


def build() -> str:
    """The build named in health, captures and the UI footer."""
    from . import VERSION
    return STANDALONE_BUILD if standalone() else VERSION
