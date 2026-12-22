from pathlib import Path

CORE = Path(__file__).parents[1] / "agent" / "core"


def test_core_has_no_driver_or_cloud_imports():
    for file in CORE.glob("*.py"):
        text = file.read_text(encoding="utf-8")
        for banned in ("import pyodbc", "from azure", "import azure", "agent.connectors"):
            assert banned not in text, f"{file.name} uses {banned}"
