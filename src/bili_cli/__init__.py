__version__ = "1.4.0"

# Point curl / httpx at certifi + the user's extra CA PEM before anything opens a connection.
# Some upos upload edges only send the leaf certificate, and antivirus HTTPS scanners re-sign with
# their own root — both make certifi fail with `curl: (60) unable to get local issuer certificate`.
# See ca_bundle.py: BILI_CLI_CA_BUNDLE (or <config dir>/cacert-bili.pem) adds the missing certs.
from .ca_bundle import install_ca_bundle as _install_ca_bundle

_install_ca_bundle()
