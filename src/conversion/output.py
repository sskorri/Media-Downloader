"""Publish complete conversions alongside earlier results without overwriting them."""

from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from src.storage import move_if_missing


def check_cancelled(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise CancelledError("Conversion cancelled.")


@dataclass(frozen=True)
class ConversionOutput:
    temporary: Path
    destination: Path
    cancel: Event | None

    def publish(self) -> Path:
        for number in count(1):
            check_cancelled(self.cancel)
            target = self.destination
            if number > 1:
                target = target.with_name(f"{target.stem} ({number}){target.suffix}")
            try:
                move_if_missing(self.temporary, target)
            except FileExistsError:
                continue
            return target


@contextmanager
def conversion_output(source: Path, output_dir: Path, suffix: str, cancel: Event | None):
    check_cancelled(cancel)
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    # Stage on the destination volume, including when the source is on another drive.
    with TemporaryDirectory(prefix=".conversion-", dir=directory) as staging:
        temporary = Path(staging) / ("result" + suffix)
        temporary.touch()
        yield ConversionOutput(temporary, directory / (Path(source).stem + suffix), cancel)
