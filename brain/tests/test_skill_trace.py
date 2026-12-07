"""What a sandboxed run did with files and programs (brain/skills/trace.py), and
the system-call filter that keeps it visible (brain/skills/seccomp.py).

The real tests need `bwrap` and `strace` and are skipped without them."""

from __future__ import annotations

import json
import shutil

import pytest

from brain.config import SkillsConfig
from brain.skills import trace
from brain.skills.audit import AuditError, AuditLog
from brain.skills.sandbox import SandboxPolicy
from brain.tests.test_sandbox import MemoryAudit, make_runner, needs_bwrap

needs_strace = pytest.mark.skipif(
    shutil.which("strace") is None, reason="strace is not installed"
)


# --- levels -----------------------------------------------------------------------


def test_the_level_is_full_unless_lowered_in_general_or_for_a_skill():
    assert SkillsConfig().file_audit_for("any") == "full"
    cfg = SkillsConfig(
        file_audit="reduced", file_audit_by_skill={"trusted": "off"}
    )
    assert cfg.file_audit_for("trusted") == "off"
    assert cfg.file_audit_for("other") == cfg.file_audit_for(None) == "reduced"
    with pytest.raises(ValueError):
        SkillsConfig.model_validate({"file_audit_by_skill": {"x": "none"}})


# --- reading the tracer's output ----------------------------------------------------

START = [
    '10 execve("/usr/bin/bwrap", ["bwrap"], ["A=1"]) = 0',
    '11 openat(AT_FDCWD</>, "/setup", O_RDONLY) = 3</setup>',
    '12 chdir("/work")                   = 0',
    '12 execve("/bin/tool", ["tool", "a, b)", "q\\"q"], ["SECRET=hunter2"]) = 0',
]


def interpret(lines: list[str], level: str = "full"):
    records: list[tuple[str, dict]] = []
    reader = trace.Interpreter(level, lambda e, f: records.append((e, f)))
    for line in START + lines:
        reader.line(line)
    return reader, records


def test_nothing_before_the_command_and_no_environment_is_recorded():
    reader, records = interpret([])
    assert records == [
        (
            "proc.exec",
            {"program": "/bin/tool", "args": ["tool", "a, b)", 'q"q']},
        )
    ]
    assert reader.started and "hunter2" not in str(records)


def test_opens_say_how_and_where_even_through_links_and_odd_names():
    _, records = interpret(
        [
            '12 openat(AT_FDCWD</work>, "in", O_RDONLY|O_CLOEXEC) = 3</data/real>',
            '12 openat(AT_FDCWD</work>, "a\\n\\"\\303\\251, )", O_WRONLY|O_CREAT, 0666) = -1 EROFS (Read-only)',
            '12 openat(5</data/dir>, "x", O_RDWR) = 6</data/dir/x\\76y>',
        ]
    )
    first, second, third = [f for e, f in records if e == "file.open"]
    assert first == {"path": "/data/real", "mode": "read", "asked": "/work/in"}
    assert (second["path"], second["mode"]) == ('/work/a\n"é, )', "write")
    assert second["error"] == "EROFS" and second["create"] is True
    assert (third["path"], third["asked"]) == ("/data/dir/x>y", "/data/dir/x")


def test_relative_names_are_completed_and_say_how_sure_that_is():
    _, records = interpret(
        [
            '12 openat(5</data>, "x", O_RDONLY) = -1 ENOENT (No)',
            '12 unlinkat(AT_FDCWD</work>, "known", 0) = 0',
            '12 chdir("sub" <unfinished ...>',
            '13 unlink("never-seen") = 0',
            "12 <... chdir resumed>)             = 0",
            '12 rename("a", "/b") = 0',
            '13 openat(AT_FDCWD</other>, "y", O_RDONLY) = -1 ENOENT (No)',
            "13 fchdir(3</elsewhere>) = 0",
            '13 symlink("/etc/shadow", "l") = 0',
        ]
    )
    assert [f for e, f in records if e != "proc.exec"] == [
        {"path": "/data/x", "mode": "read", "error": "ENOENT"},
        {"op": "delete", "path": "/work/known"},
        {"op": "delete", "path": "never-seen", "relative": True},
        {"op": "rename", "path": "/work/sub/a", "to": "/b", "cwd_assumed": True},
        {"path": "/other/y", "mode": "read", "error": "ENOENT"},
        {"op": "symlink", "path": "/elsewhere/l", "to": "/etc/shadow", "cwd_assumed": True},
    ]  # fmt: skip


def test_repeats_are_counted_and_unreadable_lines_too():
    again = '12 mkdir("/tmp/d", 0777) = -1 EEXIST (File exists)'
    reader, records = interpret([again, again, "12 mkdir(garbage", "12 odd"])
    assert len(records) == 2
    assert (reader.repeats, reader.unparsed) == (1, 2)


def test_reduced_only_counts_reads_of_system_files():
    lines = [
        '12 openat(AT_FDCWD</>, "/usr/lib/a.so", O_RDONLY) = 3</usr/lib/a.so>',
        '12 openat(AT_FDCWD</>, "/usr/lib/none", O_RDONLY) = -1 ENOENT (No)',
        '12 openat(AT_FDCWD</>, "/usr/secret", O_RDONLY) = -1 EACCES (Denied)',
        '12 openat(AT_FDCWD</>, "/usr/x", O_WRONLY) = -1 EROFS (Read-only)',
        '12 openat(AT_FDCWD</>, "/etc/shadow", O_RDONLY) = -1 ENOENT (No)',
        '12 openat(AT_FDCWD</>, "/usrx", O_RDONLY) = 3</usrx>',
        '12 unlink("/usr/lib/a.so") = -1 EROFS (Read-only)',
    ]
    reader, records = interpret(lines, "reduced")
    assert [f.get("path", f.get("program")) for _, f in records] == [
        "/bin/tool", "/usr/secret", "/usr/x", "/etc/shadow", "/usrx",
        "/usr/lib/a.so",
    ]  # fmt: skip
    assert reader.skipped == 2
    assert len(interpret(lines)[1]) == len(lines) + 1


def test_looking_at_files_is_recorded_and_reduced_keeps_only_failures():
    lines = [
        '12 newfstatat(AT_FDCWD</work>, "here", {st_mode=S_IFREG|0644, ...}, 0) = 0',
        '12 statx(AT_FDCWD</work>, "/home/u/.ssh/id", 0, STATX_ALL, 0x1) = -1 ENOENT (No)',
        '12 access("/usr/lib/maybe", R_OK) = -1 ENOENT (No)',
        '12 newfstatat(3</work/here>, "", {st_mode=S_IFREG|0644, ...}, AT_EMPTY_PATH) = 0',
    ]
    full = [f["path"] for e, f in interpret(lines)[1] if e == "file.lookup"]
    assert full == ["/work/here", "/home/u/.ssh/id", "/usr/lib/maybe"]
    reader, records = interpret(lines, "reduced")
    assert [f["path"] for e, f in records if e == "file.lookup"] == [
        "/home/u/.ssh/id"
    ]
    assert reader.skipped == 2


def test_a_flood_of_reads_cannot_crowd_out_changes(monkeypatch):
    monkeypatch.setattr(trace, "MAX_READS", 2)
    reads = [
        f'12 openat(AT_FDCWD</>, "/d/{i}", O_RDONLY) = 3</d/{i}>'
        for i in range(5)
    ]
    reader, records = interpret([*reads, '12 unlink("/d/0") = 0'])
    assert [e for e, _ in records].count("trace.limit") == 1
    assert records[-1][0] == "file.change" and reader.dropped == 3


# --- real runs --------------------------------------------------------------------


def of(audit: MemoryAudit, event: str) -> list[dict]:
    return [r for r in audit.records if r["event"] == event]


@needs_bwrap
@needs_strace
async def test_a_run_records_the_files_it_touched_and_programs_it_started(
    tmp_path,
):
    readable, writable = tmp_path / "in", tmp_path / "out"
    readable.mkdir()
    writable.mkdir()
    (readable / "data").write_text("contents-not-to-be-logged")
    audit = MemoryAudit()
    script = (
        f"cat {readable}/data > {writable}/copy; cd {writable}; mv copy moved;"
        " rm moved; cat /etc/shadow; touch " + str(readable) + "/no; exit 3"
    )
    r = await make_runner(audit=audit).run(
        ["/bin/sh", "-c", script],
        SandboxPolicy(
            read_paths=(readable,),
            write_paths=(writable,),
            env={"API_KEY": "s3cret"},
        ),
    )
    assert r.returncode == 3 and not r.stopped, r.stderr
    events = [x["event"] for x in audit.records]
    assert events[-2:] == ["trace.summary", "run.end"]
    assert "trace.incomplete" not in events
    opens = {(x["path"], x["mode"]) for x in of(audit, "file.open")}
    assert {
        (f"{readable}/data", "read"),
        (f"{writable}/copy", "write"),
    } <= opens
    # looked for and not there: not opened, still recorded
    assert any(
        x["path"] == "/etc/shadow" and x["error"] == "ENOENT"
        for x in audit.records
        if x["event"] in ("file.open", "file.lookup")
    )
    changes = [
        (x["op"], x["path"], x.get("to")) for x in of(audit, "file.change")
    ]
    assert ("rename", f"{writable}/copy", f"{writable}/moved") in changes
    assert ("delete", f"{writable}/moved", None) in changes
    assert any(
        x["path"] == f"{readable}/no" and x["error"] == "EROFS"
        for x in of(audit, "file.open")
    )
    programs = [x["args"][0] for x in of(audit, "proc.exec")]
    assert programs[0] == "/bin/sh" and {"cat", "mv", "rm"} <= set(programs)
    assert not any("bwrap" in x["program"] for x in of(audit, "proc.exec"))
    assert not any("newroot" in json.dumps(x) for x in audit.records)
    summary = of(audit, "trace.summary")[0]
    assert summary["unparsed_lines"] == 0 and summary["level"] == "full"
    text = json.dumps(audit.records)
    assert "s3cret" not in text and "contents-not-to-be-logged" not in text
    assert list(audit.directory.iterdir()) == []  # the pipe is gone


@needs_bwrap
@needs_strace
async def test_the_level_decides_how_much_is_kept():
    counts = {}
    for level in ("full", "reduced", "off"):
        audit = MemoryAudit()
        runner = make_runner(audit=audit, trace_level=lambda _, v=level: v)
        r = await runner.run(["/usr/bin/python3", "-I", "-c", "import json"])
        assert r.ok, r.stderr
        assert audit.records[0]["file_audit"] == level
        counts[level] = len(of(audit, "file.open"))
        assert bool(of(audit, "trace.summary")) == (level != "off")
        assert bool(of(audit, "proc.exec")) == (level != "off")
    assert counts["full"] > counts["reduced"] and counts["off"] == 0


# Tries each way around the tracer, and says what the pipe-holding runner left open.
EVADE = """
import ctypes, json, os, platform, threading
libc = ctypes.CDLL(None, use_errno=True)
out = {}
def call(label, *args):
    ctypes.set_errno(0)
    r = libc.syscall(*[ctypes.c_long(a) if isinstance(a, int) else a for a in args])
    out[label] = [r, ctypes.get_errno()]
    return r
arm = platform.machine() == "aarch64"
CLONE, SECCOMP = (220, 277) if arm else (56, 317)
call("io_uring", 425, 4, ctypes.create_string_buffer(256))
class Filter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte), ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint)]
class Program(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(Filter))]
allow = Program(1, ctypes.pointer(Filter(6, 0, 0, 0x7FFF0000)))
call("listener", SECCOMP, 1, 8, ctypes.byref(allow))
call("own filter", SECCOMP, 1, 0, ctypes.byref(allow))
if call("untraced", CLONE, 0x00800000 | 17, 0, 0, 0, 0) == 0:
    os._exit(0)
class Args(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in ("flags", "pidfd", "ctid", "ptid", "sig", "stack", "size", "tls")]
if call("untraced3", 435, ctypes.byref(Args(flags=0x00800000, sig=17)), 64) == 0:
    fd = libc.open(b"/tmp/unseen", 0o101, 0o600)
    print("child opened" if fd >= 0 else "child blocked", flush=True)
    os._exit(0)
if out["untraced3"][0] > 0:
    os.waitpid(out["untraced3"][0], 0)
t = threading.Thread(target=lambda: None); t.start(); t.join()
out["fds"] = []
for fd in os.listdir("/proc/self/fd"):
    try: out["fds"].append(os.readlink("/proc/self/fd/" + fd))
    except OSError: pass
print(json.dumps(out))
"""


@needs_bwrap
@needs_strace
async def test_the_ways_around_the_trace_are_closed():
    audit = MemoryAudit()
    r = await make_runner(audit=audit).run(
        ["/usr/bin/python3", "-I", "-c", EVADE]
    )
    assert r.ok, r.stderr
    assert "child opened" not in r.stdout
    out = json.loads(r.stdout.splitlines()[-1])
    assert out["io_uring"] == [-1, 38]  # ENOSYS
    assert out["listener"] == [-1, 1] and out["untraced"] == [-1, 1]  # EPERM
    assert out["own filter"] == [0, 0]
    assert not any("trace" in fd or "pipe" == fd for fd in out["fds"])


@needs_bwrap
async def test_the_filter_applies_even_when_nothing_is_traced():
    r = await make_runner(trace_level=lambda _: "off").run(
        ["/usr/bin/python3", "-I", "-c", EVADE]
    )
    assert '"io_uring": [-1, 38]' in r.stdout, r.stderr


@needs_bwrap
@needs_strace
async def test_a_time_limit_still_ends_a_traced_run():
    audit = MemoryAudit()
    r = await make_runner(audit=audit).run(
        ["/bin/sh", "-c", "sleep 30"], timeout_s=1
    )
    assert r.timed_out and r.duration_s < 10
    assert audit.records[-1]["event"] == "run.end"


@needs_bwrap
@needs_strace
async def test_a_run_whose_activity_cannot_be_recorded_is_stopped():
    class FailsOnFiles(MemoryAudit):
        def write(self, event, run=None, /, **fields):
            if event == "file.open":
                raise AuditError("full")
            super().write(event, run, **fields)

    audit = FailsOnFiles()
    r = await make_runner(audit=audit).run(
        ["/bin/sh", "-c", "cat /usr/bin/true >/dev/null; sleep 1"]
    )
    assert "could not be recorded" in r.stopped and not r.ok


@needs_bwrap
async def test_without_strace_a_traced_run_does_not_start(
    monkeypatch, tmp_path
):
    which = shutil.which
    monkeypatch.setattr(
        trace.shutil,
        "which",
        lambda name, **kw: None if name == "strace" else which(name, **kw),
    )
    log = AuditLog(tmp_path / "audit")
    with pytest.raises(RuntimeError, match="strace"):
        await make_runner(audit=log).run(["/usr/bin/true"])


@needs_bwrap
@needs_strace
async def test_the_trace_pipe_works_in_the_real_log_directory(tmp_path):
    log = AuditLog(tmp_path / "audit")
    r = await make_runner(audit=log).run(["/usr/bin/true"])
    assert r.ok, r.stderr
    assert [p.suffix for p in log.directory.iterdir()] == [".jsonl"]
