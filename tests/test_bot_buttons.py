import httpx
import respx

from conftest import HA
from homelab_bot.agent import AgentConfig
from homelab_bot.bot import Bot, SessionStore
from homelab_mcp.actions import ActionStore
from homelab_mcp.server import build_registry, build_services


class FakeUser:
    def __init__(self, uid): self.id = uid


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.answers, self.edits = [], []

    async def answer(self, text=None, show_alert=False): self.answers.append(text)
    async def edit_message_text(self, text): self.edits.append(text)


class FakeUpdate:
    def __init__(self, uid, data):
        self.effective_user = FakeUser(uid)
        self.callback_query = FakeQuery(data)


class FakeMsg:
    def __init__(self): self.sent = []
    async def reply_text(self, text, reply_markup=None): self.sent.append((text, reply_markup))


def make_bot(cfg, tmp_path, client):
    store = ActionStore(cfg.actions_db)
    reg = build_registry(build_services(cfg, client))
    return Bot({42}, AgentConfig(), str(tmp_path), SessionStore(tmp_path / "s.json"), store, reg), store


@respx.mock
async def test_approve_button_executes_once(cfg, tmp_path):
    svc = respx.post(f"{HA}/api/services/light/turn_on").mock(return_value=httpx.Response(200, json=[]))
    async with httpx.AsyncClient() as client:
        bot, store = make_bot(cfg, tmp_path, client)
        aid = store.create("ha.light.turn_on", {"domain": "light", "service": "turn_on",
                                                "entity_id": "light.kitchen", "data": {}}, "turn on Kitchen", "pending", 600)
        msg = FakeMsg()
        await bot.show_pending(msg, 0)
        text, kb = msg.sent[0]
        assert "turn on Kitchen" in text
        assert [b.callback_data for b in kb.inline_keyboard[0]] == [f"a:{aid}", f"c:{aid}"]

        up = FakeUpdate(42, f"a:{aid}")
        await bot.on_button(up, None)
        assert svc.call_count == 1 and up.callback_query.edits[-1].startswith("✅ Done")
        again = FakeUpdate(42, f"a:{aid}")
        await bot.on_button(again, None)
        assert svc.call_count == 1 and "Already decided" in again.callback_query.edits[-1]


@respx.mock
async def test_stranger_cannot_approve(cfg, tmp_path):
    svc = respx.post(f"{HA}/api/services/light/turn_on").mock(return_value=httpx.Response(200, json=[]))
    async with httpx.AsyncClient() as client:
        bot, store = make_bot(cfg, tmp_path, client)
        aid = store.create("ha.light.turn_on", {"domain": "light", "service": "turn_on",
                                                "entity_id": "light.kitchen", "data": {}}, "x", "pending", 600)
        up = FakeUpdate(999, f"a:{aid}")
        await bot.on_button(up, None)
    assert not svc.called and up.callback_query.answers == ["Not allowed."]
    assert store.get(aid)["status"] == "pending"


async def test_cancel_button(cfg, tmp_path):
    async with httpx.AsyncClient() as client:
        bot, store = make_bot(cfg, tmp_path, client)
        aid = store.create("ha.light.turn_on", {}, "x", "pending", 600)
        up = FakeUpdate(42, f"c:{aid}")
        await bot.on_button(up, None)
    assert store.get(aid)["status"] == "cancelled" and up.callback_query.edits[-1].startswith("❌ Cancelled")


@respx.mock
async def test_only_approvers_approve_but_anyone_allowed_cancels(cfg, tmp_path):
    svc = respx.post(f"{HA}/api/services/light/turn_on").mock(return_value=httpx.Response(200, json=[]))
    async with httpx.AsyncClient() as client:
        store = ActionStore(cfg.actions_db)
        bot = Bot({42, 7}, AgentConfig(), str(tmp_path), SessionStore(tmp_path / "s.json"), store,
                  build_registry(build_services(cfg, client)), approvers={42})
        aid = store.create("ha.light.turn_on", {"domain": "light", "service": "turn_on",
                                                "entity_id": "light.kitchen", "data": {}}, "x", "pending", 600)
        up = FakeUpdate(7, f"a:{aid}")
        await bot.on_button(up, None)
        assert not svc.called and store.get(aid)["status"] == "pending"
        assert "approver" in up.callback_query.answers[0]
        await bot.on_button(FakeUpdate(7, f"c:{aid}"), None)
    assert store.get(aid)["status"] == "cancelled"
