from pathlib import Path
from types import SimpleNamespace

import pytest
from docling.exceptions import ConversionError

from app import extraction
from app.config import settings

OOM = "CUDA out of memory. Tried to allocate 720.00 MiB."


@pytest.fixture
def converters(monkeypatch):
    """Fake converters by device: each returns, or raises, what the test puts in `outcome`."""
    outcome, calls = {}, []

    def converter(device):
        def convert(path):
            calls.append(device)
            if isinstance(out := outcome[device], Exception):
                raise out
            return out
        return SimpleNamespace(convert=convert)

    monkeypatch.setattr(settings, "docling_device", "cuda")
    monkeypatch.setattr(extraction, "_converter", converter)
    return outcome, calls


def result(*errors):
    return SimpleNamespace(errors=[SimpleNamespace(error_message=m) for m in errors])


def test_gpu_out_of_memory_falls_back_to_cpu(converters):
    outcome, calls = converters
    cpu = result()
    outcome |= {"cuda": ConversionError(f"Conversion failed for: a.jpg with status: failure. Errors: {OOM}"),
                "cpu": cpu}
    assert extraction._convert(Path("a.jpg")) is cpu and calls == ["cuda", "cpu"]
    calls.clear()
    outcome["cuda"] = result(OOM)  # a multi-page PDF: a partial success without the failed page
    assert extraction._convert(Path("a.pdf")) is cpu and calls == ["cuda", "cpu"]


def test_other_failures_are_not_retried(converters):
    outcome, calls = converters
    outcome["cuda"] = partial = result("Table structure failed")
    assert extraction._convert(Path("a.pdf")) is partial and calls == ["cuda"]
    outcome["cuda"] = ConversionError("Conversion failed for: a.pdf with status: failure.")
    with pytest.raises(ConversionError):
        extraction._convert(Path("a.pdf"))
    assert calls == ["cuda", "cuda"]
