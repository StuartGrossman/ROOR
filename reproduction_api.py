"""Read-only access to an immutable, verified backtest release."""
import hashlib
import json
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

CURRENT = 'starter400-two-adds-20261018-v1'
RELEASES = frozenset({CURRENT})
DEFAULT_ROOT = Path(__file__).resolve().parent / 'reproductions'


class ExpectedResults(BaseModel):
    netPnl: str
    endingCash: str
    fundedTrades: int
    closedTrades: int


class ReplayVerification(BaseModel):
    passed: Literal[True]
    comparedFiles: list[str]
    cashflowNet: str


class BacktestManifest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    title: str
    parserVersion: str
    startDate: date
    endDate: date
    sessions: int
    profileSha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    rulesSha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected: ExpectedResults
    sourceMessages: int
    quoteContracts: int
    quoteFiles: int
    sizeBytes: int = Field(gt=0)
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    downloadPath: str
    runtime: str
    assumptions: list[str]
    verification: ReplayVerification


def install_backtest_routes(app, root=DEFAULT_ROOT):
    root = Path(root).resolve()

    @lru_cache(maxsize=4)
    def verified_release(release_id, manifest_stat, archive_stat):
        # Only an allowlisted release ID can reach here; never accept caller paths.
        manifest = BacktestManifest.model_validate_json((root / (release_id + '.json')).read_text())
        archive = root / (release_id + '.zip')
        with archive.open('rb') as stream:
            actual_hash = hashlib.file_digest(stream, 'sha256').hexdigest()
        if (manifest.id != release_id or manifest.sizeBytes != archive_stat[0]
                or manifest.sha256 != actual_hash
                or manifest.downloadPath != f'/api/v1/backtests/{release_id}/download'):
            raise ValueError('Invalid backtest release')
        return manifest

    def release(backtest_id):
        release_id = CURRENT if backtest_id == 'current' else backtest_id
        if release_id not in RELEASES:
            raise HTTPException(404)
        try:
            paths = [root / (release_id + suffix) for suffix in ('.json', '.zip')]
            if any(p.is_symlink() or not p.resolve().is_relative_to(root) for p in paths):
                raise ValueError('Unsafe release path')
            fingerprints = [(s.st_size, s.st_mtime_ns, s.st_ino) for s in (p.stat() for p in paths)]
            return verified_release(release_id, *fingerprints), paths[1]
        except (OSError, ValueError, TypeError, KeyError):
            raise HTTPException(503) from None

    @app.get('/api/v1/backtests/{backtest_id}', response_model=BacktestManifest,
             tags=['Backtest reproduction'], responses={404: {'description': 'Unknown snapshot'}})
    def backtest_manifest(backtest_id: str):
        """Use `current` to discover the selected snapshot; save its immutable ID and SHA-256."""
        return release(backtest_id)[0]

    @app.get('/api/v1/backtests/{backtest_id}/download', response_class=FileResponse,
             tags=['Backtest reproduction'],
             responses={200: {'description': 'Frozen reproduction ZIP', 'content': {'application/zip': {}}},
                        206: {'description': 'Resumable ZIP byte range'}, 404: {'description': 'Unknown snapshot'}})
    def backtest_download(backtest_id: str):
        """Download frozen data, parsing/strategy code, settings, dependencies and expected results."""
        manifest, archive = release(backtest_id)
        return FileResponse(archive, media_type='application/zip', filename=archive.name,
                            headers={'ETag': '"' + manifest.sha256 + '"'})
