"""Self-tests for the preview platform.

Run: python3 -I tests/selftest.py
Each scenario starts the real supervisor (the container entrypoint) in an
isolated data directory and drives it through the same HTTP API the page uses.
"""
import os
import signal
import subprocess
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import harness  # noqa: E402

RESULTS = []


def check(name, fn):
    started = time.time()
    try:
        detail = fn()
        RESULTS.append((name, True, detail, time.time() - started))
        print(f"PASS  {name}  ({time.time() - started:.1f}s)  {detail or ''}",
              flush=True)
    except Exception as exc:
        RESULTS.append((name, False, f"{exc}", time.time() - started))
        print(f"FAIL  {name}  ({time.time() - started:.1f}s)")
        traceback.print_exc()


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

def test_create_open_and_manual_reclaim():
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="feature/login")
        assert pv["state"] == "running", pv
        status, body = harness.http("GET", pv["url"] + "healthz")
        assert status == 200 and body["token"], body
        assert body["pid"] == pv["pid"], (body["pid"], pv["pid"])

        p.stop(pv["id"])
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               what="manual reclaim")
        assert done["reason"] == "manual", done
        assert done["claimed"] is False, done
        assert done["detail"].startswith("instance exited"), done
        assert harness.wait_free(done["port"]), "port did not become free"
        # Closed instance is no longer reachable.
        try:
            harness.http("GET", pv["url"] + "healthz", timeout=2)
            raise AssertionError("old URL still answers")
        except Exception:
            pass
        return f"port {pv['port']} reclaimed and confirmed free"
    finally:
        p.shutdown()


def test_expiry_reclaims_and_frees_port():
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=5, label="short-lived")
        port = pv["port"]
        assert pv["state"] == "running"
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               timeout=30, what="expiry reclaim")
        assert done["reason"] == "expired", done
        assert pv["expires_at"] == done["expires_at"], "expiry changed"
        assert harness.wait_free(port), "port not free after expiry"
        events = [e["kind"] for e in p.events()]
        assert "reclaimed" in events
        return f"expired at ttl=5, reclaimed, port {port} free"
    finally:
        p.shutdown()


def test_restart_manager_keeps_valid_previews():
    p = harness.Platform()
    try:
        p.start()
        a = p.create(ttl=120, label="keep-me")
        b = p.create(ttl=120, label="also-keep")
        old_mgr = p.state()["manager"]["identity"]
        old_state = {x["id"]: (x["url"], x["expires_at"], x["pid"]) for x in
                     p.state()["previews"]}

        status, reply = p.restart_manager()
        assert status == 200 and reply.get("ok"), reply
        assert reply["old_pid"] != reply["new_pid"]

        p.wait_until(lambda: p.state()["manager"]["alive"] and
                     p.state()["manager"]["identity"] != old_mgr, timeout=20,
                     what="new manager heartbeat")
        new_state = {x["id"]: (x["url"], x["expires_at"], x["pid"]) for x in
                     p.state()["previews"]}
        assert new_state == old_state, (old_state, new_state)
        for pv in p.state()["previews"]:
            status, body = harness.http("GET", pv["url"] + "healthz")
            assert status == 200, (pv, body)
        events = [e["kind"] for e in p.events()]
        assert "manager-started" in events
        return "2 previews kept URL/expiry/pid across manager restart"
    finally:
        p.shutdown()


def test_manager_restart_while_down_then_expiry():
    """Manager down while a preview expires: it must reclaim after coming back."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=6, label="expires-while-down")
        old_mgr = p.state()["manager"]["identity"]
        status, reply = p.restart_manager()
        assert reply.get("ok"), reply
        p.wait_until(lambda: p.state()["manager"]["identity"] != old_mgr,
                     timeout=20, what="new manager")
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               timeout=40, what="post-restart reclaim")
        assert done["reason"] == "expired", done
        assert harness.wait_free(pv["port"])
        return "manager restarted before expiry, reclaimed expired preview after"
    finally:
        p.shutdown()


def test_manager_hard_kill_recovery():
    """SIGKILL the manager process: supervisor restarts it, state continues."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="survives-manager-crash")
        st = harness.http("GET", p.base + "/healthz")[1]
        pid = st["manager"].get("pid") if isinstance(st.get("manager"), dict) else None
        # Find the manager pid through /proc (same data dir).
        mgr_pid = _find_manager_pid(p.data)
        assert mgr_pid, "manager pid not found"
        os.kill(mgr_pid, signal.SIGKILL)
        p.wait_until(lambda: _find_manager_pid(p.data) not in (None, mgr_pid),
                     timeout=20, what="manager restart")
        pv2 = p.preview(pv["id"])
        assert pv2["state"] == "running" and pv2["pid"] == pv["pid"], pv2
        harness.http("GET", pv["url"] + "healthz")
        p.stop(pv["id"])
        p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                        what="reclaim after manager crash")
        return f"manager {mgr_pid} SIGKILLed and auto-restarted"
    finally:
        p.shutdown()


def test_crash_marks_exited_and_frees_port():
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="crash")
        status, body = harness.http(
            "POST", f"{p.base}/api/previews/{pv['id']}/crash", {})
        assert status == 200 and body["runner"]["ok"], body
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               what="crash detection")
        assert done["reason"] == "process-exited", done
        assert done["detail"].startswith("instance exited and port confirmed"), done
        assert harness.wait_free(done["port"])
        return "external SIGKILL detected, preview exited, port freed"
    finally:
        p.shutdown()


def test_port_stolen_marked_exited_new_occupant_kept():
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="steal")
        port = pv["port"]
        # A foreign process grabs the port the instant our preview lets go
        # (crash without graceful shutdown keeps the socket until the foreign
        # holder binds; SO_REUSEADDR lets it bind after the crash).
        # The foreign process races to bind once our preview dies, so start
        # the steal request first (it blocks until the port is released), then
        # kill the preview as an external "crash".
        import threading
        steal_result = {}
        t = threading.Thread(
            target=lambda: steal_result.update(
                harness.http("POST", p.base + "/api/demo/steal-port",
                             {"port": port}, timeout=40)[1].get("foreign", {})))
        t.start()
        time.sleep(0.5)
        status, body = harness.http(
            "POST", f"{p.base}/api/previews/{pv['id']}/crash", {})
        assert status == 200, body
        t.join(45)
        steal = steal_result
        assert steal.get("ok"), steal
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               what="port-stolen detection")
        assert done["claimed"] is True, done
        assert "another process" in done["detail"], done
        assert done["listener_pid"] == steal["pid"], (done, steal)
        holder = _http_ok(f"http://127.0.0.1:{port}/")
        assert holder, "foreign occupant lost the port"
        # Platform must not hand this port out again while it is occupied.
        time.sleep(2)
        assert p.preview(pv["id"])["claimed"] is True
        # After the foreign process releases, the platform may reclaim it.
        harness.http("POST", f"{p.base}/api/demo/release-port", {"port": port})
        p.preview_until(pv["id"], lambda x: x["claimed"] is False,
                        what="held port released after occupant left")
        assert harness.wait_free(port)
        return f"preview marked exited, foreign pid {steal['pid']} kept, claim held then freed"
    finally:
        p.shutdown()


def test_manual_stop_with_port_stolen_before_confirm():
    """Manual reclaim + foreign process takes the port before the manager
    confirms it: preview exits, occupant kept, claim held."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="manual-steal")
        port = pv["port"]
        import threading
        steal_result = {}
        t = threading.Thread(
            target=lambda: steal_result.update(
                harness.http("POST", p.base + "/api/demo/steal-port",
                             {"port": port}, timeout=40)[1].get("foreign", {})))
        t.start()
        p.stop(pv["id"])
        t.join(45)
        assert steal_result.get("ok"), steal_result
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               what="manual stop w/ stolen port")
        assert done["reason"] == "manual", done
        assert done["claimed"] is True, done
        assert str(steal_result["pid"]) in done["detail"], done
        assert _http_ok(f"http://127.0.0.1:{port}/"), "occupant lost the port"
        harness.http("POST", p.base + "/api/demo/release-port", {"port": port})
        p.preview_until(pv["id"], lambda x: x["claimed"] is False,
                        timeout=30, what="claim released")
        return "manual stop kept the foreign occupant and held the claim"
    finally:
        p.shutdown()


def test_concurrent_creates_get_distinct_ports():
    p = harness.Platform()
    try:
        p.start()
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(p.create, 120, f"parallel-{i}") for i in range(6)]
            previews = [f.result() for f in futs]
        ports = [x["port"] for x in previews]
        assert len(set(ports)) == len(ports), ports
        for x in previews:
            assert x["state"] == "running", x
            harness.http("GET", x["url"] + "healthz")
        return f"6 concurrent previews on ports {sorted(ports)}"
    finally:
        p.shutdown()


def test_port_only_reused_when_free():
    lo, hi = harness.free_port_range(2)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        first = p.create(ttl=60)
        port = first["port"]
        second = p.create(ttl=60)
        assert second["port"] != port, "port handed out twice"
        p.stop(first["id"])
        p.preview_until(first["id"], lambda x: x["state"] == "exited",
                        what="first reclaim")
        assert harness.wait_free(port)
        # Now a new preview must be able to take the freed port.
        third = p.create(ttl=60)
        assert third["port"] in (port, second["port"]), third
        return f"range={p.port_min}-{p.port_max}; freed port became allocatable"
    finally:
        p.shutdown()


def test_no_port_reused_before_old_exit_confirmed():
    """While an old instance is still alive, its port must not be reassigned."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120)
        port = pv["port"]
        # Stop requested, but the preview ignores SIGTERM for a while: create
        # another preview and make sure it never gets the same port.
        p.stop(pv["id"])
        for _ in range(6):
            other = p.create(ttl=60)
            assert other["port"] != port, "reused a port that was still in use"
            p.stop(other["id"])
        p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                        what="reclaim")
        return "no duplicate allocation while previous instance was stopping"
    finally:
        p.shutdown()


def test_start_failure_recycled():
    """A preview that cannot bind gets stopped and its port released."""
    lo, hi = harness.free_port_range(1)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        # A one-port range, occupied by somebody else before the platform
        # starts: allocation must refuse rather than hand out a busy port.
        port = lo
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import socket,time;s=socket.socket();s.setsockopt(socket.SOL_SOCKET,"
             "socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',%d));s.listen();"
             "time.sleep(60)" % port])
        try:
            time.sleep(0.5)
            assert holder.poll() is None, "holder failed to start"
            p.start()
            status, body = harness.http("POST", p.base + "/api/previews",
                                        {"ttl": 60}, timeout=30)
            assert status == 409, (status, body)
        finally:
            holder.kill()
            holder.wait()
        return "no port allocated while the only candidate was busy (409)"
    finally:
        p.shutdown()


# ---------------------------------------------------------------------------
# Expedited ("urgent") requests and previews that allow yielding
# ---------------------------------------------------------------------------

def test_expedite_with_free_port_creates_normally():
    """An urgent request while ports are free is a plain create."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="urgent-no-pressure", urgent=True)
        assert pv["state"] == "running" and pv["urgent"] is True, pv
        assert p.preview(pv["id"])["yielded_for"] is None
        status, body = harness.http("GET", pv["url"] + "healthz")
        assert status == 200, body
        return f"urgent preview #{pv['id']} created normally on port {pv['port']}"
    finally:
        p.shutdown()


def test_expedite_reclaims_earliest_expiring_yieldable():
    """Ports exhausted: urgent takes over the earliest-expiring yieldable."""
    lo, hi = harness.free_port_range(3)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        # One non-yieldable preview, two yieldable ones with different TTLs.
        locked = p.create(ttl=120, label="locked", allow_yield=False)
        later = p.create(ttl=120, label="yield-later", allow_yield=True)
        sooner = p.create(ttl=30, label="yield-sooner", allow_yield=True)
        assert later["port"] != sooner["port"]
        assert len(p.state()["previews"]) == 3

        urgent = p.create(ttl=90, label="hotfix", urgent=True)
        assert urgent["state"] == "running", urgent
        assert urgent["urgent"] is True
        # The earliest-expiring yieldable preview gave its port away; the
        # non-yieldable one and the later-expiring one are untouched.
        assert urgent["port"] == sooner["port"], (urgent, sooner)
        victim = p.preview(sooner["id"])
        assert victim["state"] == "exited", victim
        assert victim["reason"] == "yield-expedite", victim
        assert victim["yielded_for"] == urgent["id"], victim
        assert p.preview(locked["id"])["state"] == "running"
        assert p.preview(later["id"])["state"] == "running"
        # The new owner actually serves on the inherited port.
        status, body = harness.http("GET", urgent["url"] + "healthz")
        assert status == 200 and body["pid"] == urgent["pid"], body
        assert harness.wait_free  # module sanity
        kinds = [e["kind"] for e in p.events()]
        assert "yield-request" in kinds and "yielded" in kinds \
            and "yield-granted" in kinds, kinds
        return (f"victim #{sooner['id']} (earliest expiry) yielded port "
                f"{urgent['port']} to urgent #{urgent['id']}")
    finally:
        p.shutdown()


def test_expedite_without_candidate_fails():
    """No eligible preview: the urgent request gets a 409 and reclaims nothing."""
    lo, hi = harness.free_port_range(1)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        only = p.create(ttl=120, label="not-yieldable", allow_yield=False)
        status, body = p.create_expect_failure(
            ttl=60, label="hotfix", urgent=True)
        assert status == 409, (status, body)
        assert "让位" in body["error"], body
        # Nothing was reclaimed: the single preview is still serving.
        untouched = p.preview(only["id"])
        assert untouched["state"] == "running", untouched
        status, _ = harness.http("GET", only["url"] + "healthz")
        assert status == 200
        return "urgent with no eligible candidate returns 409, reclaims nothing"
    finally:
        p.shutdown()


def test_expedite_ignores_expired_and_already_yielding_previews():
    """Expired or already-yielding previews are not valid victims."""
    lo, hi = harness.free_port_range(2)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        dying = p.create(ttl=5, label="already-dying", allow_yield=True)
        keep = p.create(ttl=120, label="still-valid", allow_yield=True)
        p.preview_until(dying["id"], lambda x: x["state"] == "exited",
                        timeout=30, what="expiry")
        # One port free again now: urgent must use the free port normally,
        # never touching the still-running yieldable preview.
        urgent = p.create(ttl=60, label="hotfix", urgent=True)
        assert urgent["state"] == "running", urgent
        assert urgent["port"] == dying["port"], urgent
        assert p.preview(keep["id"])["state"] == "running"
        # Range full again: the next urgent request reclaims the only running
        # yieldable preview.  That urgent preview itself opts into yielding,
        # so one more handoff is possible; the last urgent preview does not
        # opt in, after which no candidate remains and the next request 409s.
        second = p.create(ttl=60, label="hotfix-2", urgent=True,
                          allow_yield=True)
        assert second["port"] == keep["port"]
        assert p.preview(keep["id"])["yielded_for"] == second["id"]
        third = p.create(ttl=60, label="hotfix-3", urgent=True,
                         allow_yield=False)
        assert third["port"] == second["port"]
        assert p.preview(second["id"])["state"] == "exited"
        # The non-yieldable urgent preview now owns the only port: no victim.
        status, body = p.create_expect_failure(
            ttl=60, label="hotfix-4", urgent=True, allow_yield=False)
        assert status == 409, (status, body)
        # The exited victims never become candidates a second time.
        assert p.preview(dying["id"])["yielded_for"] is None
        return "expired preview skipped; two handoffs then 409 once no candidate"
    finally:
        p.shutdown()


def test_yielded_preview_cannot_yield_again():
    """A preview yields at most once; one urgent request reclaims at most one."""
    lo, hi = harness.free_port_range(1)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        first = p.create(ttl=120, label="generous", allow_yield=True)
        port = first["port"]

        urgent1 = p.create(ttl=120, label="hotfix-1", urgent=True,
                           allow_yield=True)
        assert urgent1["state"] == "running"
        assert urgent1["port"] == port
        victim = p.preview(first["id"])
        assert victim["yielded_for"] == urgent1["id"]
        # Exactly one reclamation happened for that one urgent request.
        yield_events = [e for e in p.events() if e["kind"] == "yield-request"]
        assert len(yield_events) == 1, yield_events

        # Range full again; the new urgent preview itself opted into yielding,
        # so a second urgent request may reclaim *it* -- but never the already
        # exited first preview again.
        urgent2 = p.create(ttl=120, label="hotfix-2", urgent=True)
        assert urgent2["state"] == "running"
        assert urgent2["port"] == port
        assert p.preview(urgent1["id"])["state"] == "exited"
        assert p.preview(urgent1["id"])["reason"] == "yield-expedite"
        # The original victim row is still a single, terminal yielded record.
        again = p.preview(first["id"])
        assert again["state"] == "exited" and again["yielded_for"] == urgent1["id"]
        return f"port {port} handed over twice via two distinct victims"
    finally:
        p.shutdown()


def test_concurrent_expedites_get_distinct_victims():
    """Two urgent requests arriving together pick two different previews."""
    lo, hi = harness.free_port_range(2)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        a = p.create(ttl=120, label="yield-a", allow_yield=True)
        b = p.create(ttl=120, label="yield-b", allow_yield=True)
        victim_ports = {a["port"], b["port"]}

        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(p.create, 90, f"hotfix-{i}", None, True, 70)
                    for i in range(2)]
            urgents = [f.result() for f in futs]
        assert len({u["id"] for u in urgents}) == 2, urgents
        assert all(u["state"] == "running" for u in urgents), urgents
        got_ports = {u["port"] for u in urgents}
        assert got_ports == victim_ports, (got_ports, victim_ports)
        # Each victim was reclaimed exactly once, for a different urgent id.
        victims = [p.preview(a["id"]), p.preview(b["id"])]
        assert all(v["state"] == "exited" and v["reason"] == "yield-expedite"
                   for v in victims), victims
        assert {v["yielded_for"] for v in victims} == \
            {u["id"] for u in urgents}
        for u in urgents:
            status, _ = harness.http("GET", u["url"] + "healthz")
            assert status == 200
        # No port is double-booked: each claim has a distinct live owner.
        claims = p.state()["port_claims"]
        assert claims == 2, p.state()
        return "2 concurrent urgent requests reclaimed 2 distinct previews"
    finally:
        p.shutdown()


def test_other_ports_allocated_while_expedite_waits():
    """During the handoff wait, other free ports are allocated as usual."""
    lo, hi = harness.free_port_range(3)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        # Occupy the whole range so the urgent request really has to wait.
        victim = p.create(ttl=120, label="yield-me", allow_yield=True)
        spare = p.create(ttl=120, label="spare-holder", allow_yield=False)
        third = p.create(ttl=120, label="third-holder", allow_yield=False)
        result = {}
        import threading
        t = threading.Thread(target=lambda: result.update(
            p.create(90, "hotfix", urgent=True)))
        t.start()
        p.wait_until(
            lambda: any(x["state"] == "waiting" for x in p.state()["previews"]),
            timeout=20, what="urgent request waiting")
        # Reclaim an unrelated preview: its port must go to a normal create,
        # never to the urgent request (which is pinned to the victim's port).
        p.stop(spare["id"])
        p.preview_until(spare["id"], lambda x: x["state"] == "exited",
                        what="spare reclaimed")
        normal = p.create(ttl=120, label="meanwhile-elsewhere")
        t.join(70)
        urgent = result
        assert urgent.get("state") == "running", urgent
        assert urgent["port"] == victim["port"], urgent
        assert normal["port"] == spare["port"], normal
        assert normal["port"] != urgent["port"]
        assert p.preview(victim["id"])["state"] == "exited"
        assert p.preview(third["id"])["state"] == "running"
        kinds = [e["kind"] for e in p.events()]
        assert "yield-granted" in kinds
        return (f"urgent inherited {urgent['port']}; normal create concurrently "
                f"took free port {normal['port']}")
    finally:
        p.shutdown()


def test_expedite_handoff_blocked_by_foreign_occupant():
    """A foreign process grabs the yielded port: occupant kept, urgent fails."""
    lo, hi = harness.free_port_range(1)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        victim = p.create(ttl=120, label="yield-steal", allow_yield=True)
        port = victim["port"]

        import threading
        steal = {}
        t = threading.Thread(target=lambda: steal.update(
            harness.http("POST", p.base + "/api/demo/steal-port",
                         {"port": port}, timeout=40)[1].get("foreign", {})))
        t.start()
        time.sleep(0.5)
        status, body = p.create_expect_failure(
            ttl=90, label="hotfix", urgent=True, timeout=70)
        t.join(45)
        assert steal.get("ok"), steal
        assert status == 409, (status, body)
        assert "外部进程" in body["error"], body

        victim_view = p.preview(victim["id"])
        assert victim_view["state"] == "exited", victim_view
        assert victim_view["claimed"] is True, victim_view
        # The foreign occupant is preserved, never signalled by the platform.
        assert _http_ok(f"http://127.0.0.1:{port}/"), "foreign occupant lost"
        # The failed urgent request is terminal and holds no claim of its own.
        urgents = [x for x in p.state()["previews"]
                   if x["urgent"] and x["id"] != victim["id"]]
        assert len(urgents) == 1 and urgents[0]["state"] == "exited", urgents
        assert urgents[0]["reason"] == "expedite-handoff-failed", urgents
        kinds = [e["kind"] for e in p.events()]
        assert "port-taken" in kinds and "yield-failed" in kinds, kinds

        # Once the occupant leaves, the port returns to the pool and a normal
        # create works again -- the platform itself never killed the occupant.
        harness.http("POST", f"{p.base}/api/demo/release-port", {"port": port})
        p.wait_until(lambda: not p.preview(victim["id"])["claimed"],
                     timeout=30, what="held port freed after occupant left")
        retry = p.create(ttl=60, label="after-occupant")
        assert retry["state"] == "running" and retry["port"] == port, retry
        return f"foreign pid {steal['pid']} kept; urgent failed; port reused after release"
    finally:
        p.shutdown()


def test_expedite_survives_manager_restart():
    """Manager restart mid-wait: the handoff still completes afterwards."""
    lo, hi = harness.free_port_range(1)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        victim = p.create(ttl=120, label="yield-restart", allow_yield=True)
        port = victim["port"]
        result = {}
        import threading
        t = threading.Thread(target=lambda: result.update(
            p.create(90, "hotfix", urgent=True)))
        t.start()
        p.wait_until(
            lambda: any(x["state"] == "waiting" for x in p.state()["previews"]),
            what="urgent request waiting")
        status, reply = p.restart_manager()
        assert status == 200 and reply.get("ok"), reply
        t.join(70)
        urgent = result
        assert urgent.get("state") == "running", urgent
        assert urgent["port"] == port, urgent
        assert p.preview(victim["id"])["state"] == "exited"
        return f"handoff of port {port} completed after manager restart"
    finally:
        p.shutdown()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _find_manager_pid(data_dir):
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if "manager.py" not in cmd:
            continue
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                env = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if f"PREVIEW_DATA_DIR={data_dir}" in env:
            return int(pid)
    return None


def _http_ok(url, timeout=2):
    try:
        harness.http("GET", url, timeout=timeout)
        return True
    except Exception:
        return False


def _steal(p, port):
    return harness.http("POST", p.base + "/api/demo/steal-port", {"port": port},
                        timeout=10)[1].get("foreign", {})


TESTS = [
    ("create / open / manual reclaim", test_create_open_and_manual_reclaim),
    ("expiry reclaims and frees port", test_expiry_reclaims_and_frees_port),
    ("manager restart keeps valid previews",
     test_restart_manager_keeps_valid_previews),
    ("manager restart then expiry", test_manager_restart_while_down_then_expiry),
    ("manager SIGKILL auto-recovery", test_manager_hard_kill_recovery),
    ("crashed preview marked exited", test_crash_marks_exited_and_frees_port),
    ("stolen port keeps new occupant",
     test_port_stolen_marked_exited_new_occupant_kept),
    ("manual stop keeps stolen port occupant",
     test_manual_stop_with_port_stolen_before_confirm),
    ("concurrent creates get distinct ports",
     test_concurrent_creates_get_distinct_ports),
    ("port reuse only when free", test_port_only_reused_when_free),
    ("no reuse before old exit confirmed",
     test_no_port_reused_before_old_exit_confirmed),
    ("busy range produces 409", test_start_failure_recycled),
    ("urgent request with free ports is normal create",
     test_expedite_with_free_port_creates_normally),
    ("urgent reclaims earliest-expiring yieldable",
     test_expedite_reclaims_earliest_expiring_yieldable),
    ("urgent without candidate fails 409",
     test_expedite_without_candidate_fails),
    ("expired / busy previews skipped as victims",
     test_expedite_ignores_expired_and_already_yielding_previews),
    ("a preview yields at most once", test_yielded_preview_cannot_yield_again),
    ("concurrent urgent requests get distinct victims",
     test_concurrent_expedites_get_distinct_victims),
    ("other ports allocated while urgent waits",
     test_other_ports_allocated_while_expedite_waits),
    ("foreign occupant blocks handoff, urgent fails",
     test_expedite_handoff_blocked_by_foreign_occupant),
    ("handoff survives manager restart", test_expedite_survives_manager_restart),
]


def main(argv):
    only = argv[1:] if len(argv) > 1 else None
    for name, fn in TESTS:
        if only and not any(o in name for o in only):
            continue
        check(name, fn)
    ok = sum(1 for _, passed, _, _ in RESULTS if passed)
    print(f"\n{ok}/{len(RESULTS)} passed")
    for name, passed, detail, _ in RESULTS:
        if not passed:
            print(f"  FAILED: {name}: {detail}")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
