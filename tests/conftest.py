"""fonola_server lee config y datos al importarse: se apuntan a carpetas temporales para no tocar los reales."""
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="fonola_server-test-"))
os.environ["FONOLA_DATA"] = str(_TMP / "data")
os.environ["FONOLA_CONFIG"] = str(_TMP / "no-existe.toml")
(_TMP / "data").mkdir()
