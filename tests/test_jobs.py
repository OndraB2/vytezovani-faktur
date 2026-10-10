import threading

from app.jobs import ProcessingQueue


def make_queue(gate: threading.Event | None = None):
    ran, finished = [], threading.Event()

    def handler(doc_id, provider):
        if gate:
            gate.wait(5)
        if doc_id == "boom":
            raise RuntimeError("broken document")
        ran.append((doc_id, provider))
        if len(ran) == 3:
            finished.set()

    return ProcessingQueue(handler), ran, finished


def test_runs_jobs_in_order_and_survives_failures():
    q, ran, finished = make_queue()
    q.start()
    for d in ("a", "boom", "b", "c"):
        q.enqueue(d, "ollama")
    assert finished.wait(5)
    q.stop()
    assert ran == [("a", "ollama"), ("b", "ollama"), ("c", "ollama")]


def test_positions_and_cancel():
    gate = threading.Event()
    q, ran, _ = make_queue(gate)
    q.start()
    assert q.enqueue("a", "ollama") == 0
    # Wait until "a" is picked up by the worker.
    for _ in range(500):
        if q.snapshot().get("a") == 0 and q.position("a") == 0:
            break
        threading.Event().wait(0.005)
    assert q.enqueue("b", "ollama") == 1
    assert q.enqueue("c", "groq") == 2
    assert q.snapshot() == {"a": 0, "b": 1, "c": 2}
    assert q.cancel("b") is True
    assert q.cancel("a") is False  # running
    assert q.position("c") == 1
    gate.set()
    q.stop()


def test_skips_deleted_documents():
    ran = []
    q = ProcessingQueue(lambda d, p: ran.append(d), exists=lambda d: d != "gone")
    q.start()
    done = threading.Event()
    q.enqueue("gone", "ollama")
    q.enqueue("kept", "ollama")
    for _ in range(500):
        if ran:
            done.set()
            break
        threading.Event().wait(0.005)
    q.stop()
    assert ran == ["kept"]


def test_stop_joins_idle_worker():
    q, _, _ = make_queue()
    q.start()
    q.stop(timeout=2)
    assert not q._thread.is_alive()
