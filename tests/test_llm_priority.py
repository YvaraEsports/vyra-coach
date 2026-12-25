"""Live-Fragen haben bei der lokalen KI Vorrang vor Hintergrund-Lernen."""
import asyncio
import types

from coach.brain import local_llm as L


def _llm():
    cfg = types.SimpleNamespace(get_path=lambda k, d=None: d)
    return L.LocalLLM(cfg)


def test_background_flag_only_inside_background_task():
    async def main():
        async def probe():
            return L.is_background()
        assert await asyncio.create_task(probe()) is False
        assert await L.background_task(probe()) is True
        assert L.is_background() is False
    asyncio.run(main())


def test_background_request_is_preempted_and_retried(monkeypatch):
    calls = []

    async def fake_stream_once(self, body):
        calls.append("bg" if L.is_background() else "fg")
        if L.is_background() and calls.count("bg") == 1:
            await asyncio.sleep(10)  # lange Fortbildungs-Anfrage
        yield "fertig"

    monkeypatch.setattr(L.LocalLLM, "_native_stream_once", fake_stream_once)
    monkeypatch.setattr(L, "FG_QUIET_S", 0.0)
    llm = _llm()

    async def main():
        bg = L.background_task(llm._native_text("sys", "lernen", max_tokens=10))
        await asyncio.sleep(0.1)
        t0 = asyncio.get_running_loop().time()
        fg = await llm._native_text("sys", "frage", max_tokens=10)
        assert asyncio.get_running_loop().time() - t0 < 1.0  # musste nicht 10 s warten
        assert fg == "fertig"
        assert await asyncio.wait_for(bg, 5) == "fertig"  # Hintergrund danach neu gestartet
    asyncio.run(main())
    assert calls[:2] == ["bg", "fg"] and calls.count("bg") == 2
