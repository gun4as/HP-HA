"""The SNMP engine is built off the event loop and never reads MIBs from disk later.

Home Assistant logged "Detected blocking call to listdir/open" twice per entry:
once from the SnmpEngine constructor and once when the first response was
decoded and pysnmp lazily loaded `__SNMPv2-MIB` to count snmpInPkts. These tests
pin both halves without opening a socket.
"""

from __future__ import annotations

import asyncio
import builtins
import os
import threading

import pysnmp.smi.builder as mib_builder
import pytest
from pysnmp.hlapi.v3arch.asyncio import SnmpEngine as RealSnmpEngine

from conftest import snmp


@pytest.fixture
def disk_reads(monkeypatch):
    """Record every listdir/open pysnmp's MIB builder makes from here on."""
    seen: list[str] = []
    real_listdir, real_open = os.listdir, builtins.open

    def listdir(*args):
        seen.append(f"listdir {args[0] if args else ''}")
        return real_listdir(*args)

    def open_(file, *args, **kwargs):
        if "pysnmp" in str(file):
            seen.append(f"open {file}")
        return real_open(file, *args, **kwargs)

    def start() -> list[str]:
        monkeypatch.setattr(mib_builder.os, "listdir", listdir)
        monkeypatch.setattr(builtins, "open", open_)
        return seen

    return start


def _receive_path_import(engine) -> None:
    # What rfc3412 MsgAndPduDispatcher.receive_message does with every response.
    engine.get_mib_builder().import_symbols("__SNMPv2-MIB", "snmpInPkts")


def test_bare_engine_reads_mibs_lazily(monkeypatch, disk_reads):
    """The control: without the preload, decoding a response would hit the disk."""
    engine = RealSnmpEngine()
    seen = disk_reads()
    _receive_path_import(engine)
    assert seen, "pysnmp no longer loads MIBs lazily - the preload may be unnecessary"


def test_preloaded_engine_never_touches_disk(monkeypatch, disk_reads):
    monkeypatch.setattr(snmp, "SnmpEngine", RealSnmpEngine)
    engine = snmp._new_engine()
    seen = disk_reads()
    _receive_path_import(engine)
    assert seen == []


def test_create_builds_engine_in_a_worker_thread(monkeypatch):
    threads: list[threading.Thread] = []

    class Recording:
        def __init__(self) -> None:
            threads.append(threading.current_thread())

        def get_mib_builder(self):
            return type("B", (), {"load_modules": lambda self, *n: None})()

        def close_dispatcher(self) -> None:
            pass

    monkeypatch.setattr(snmp, "SnmpEngine", Recording)

    async def build():
        return await snmp.SnmpClient.create(snmp.SnmpCredentials(host="192.0.2.10"))

    client = asyncio.run(build())
    assert isinstance(client._engine, Recording)
    assert threads and threads[0] is not threading.main_thread()
