"""静默模式:群开着静默 → 本群绑定 session 的每轮输出不自动转发(接收照常);投递给 agent 的
每条群消息带上提示,让它知道要回复得自己发。按群记、长期保存,与成员白名单同一做法。"""
import json
import sys as _sys

import pytest

from tests.conftest import CHAT
from tests.test_langcheck import EN_REPLY, ZH_REPLY, deliver
from tests.test_listener import add_delivery, bare_binding, make_core
from tests.test_bridgectl import _load_bridgectl
from tests.test_stop_hook import HOOK_PID, hook_env, stop, turn_jobs  # noqa: F401
from lib import ctl, paths, quietmode, texts

OTHER_CHAT = "oc_other_chat"


class TestStopHook:
    def test_quiet_chat_does_not_forward(self, hook_env):
        env = hook_env
        env.make_binding(status="active", session_id="sess-1")
        quietmode.set_quiet(CHAT, True)
        r = stop(env, msg=ZH_REPLY)
        assert r["suppressed"] and r["reason"] == "quiet"
        assert turn_jobs(env) == []

    def test_only_that_chat_is_quiet(self, hook_env):
        env = hook_env
        env.make_binding(status="active", session_id="sess-1")
        quietmode.set_quiet(OTHER_CHAT, True)
        assert stop(env, msg=ZH_REPLY)["reason"] == "enqueued"

    def test_no_language_reminder_when_quiet(self, hook_env):
        """静默时这轮输出本来就不进群,不该再拦一次要 AI 重写。"""
        env = hook_env
        bid = env.make_binding(status="active", session_id="sess-1")
        deliver(env, bid, "你检查一下这个 log", 1)
        quietmode.set_quiet(CHAT, True)
        r = stop(env, msg=EN_REPLY)
        assert r["reason"] == "quiet" and "block_reason" not in r

    def test_unreadable_file_means_not_quiet(self, hook_env):
        """文件坏了 = 没有群静默 = 照常转发(不能因为一个坏文件让转发全停)。"""
        env = hook_env
        env.make_binding(status="active", session_id="sess-1")
        paths.ensure_data_dir()
        paths.quiet_path().write_text("{oops", encoding="utf-8")
        assert stop(env, msg=ZH_REPLY)["reason"] == "enqueued"


def test_delivered_messages_carry_hint_only_while_quiet(env):
    """开着静默时投递的消息带提示;关掉后下一条就不带(每次投递时读盘,不缓存)。"""
    bid = bare_binding(env)
    core, lines = make_core(env, bid)
    quietmode.set_quiet(CHAT, True)
    add_delivery(env, bid, "om_1", {"message_id": "om_1", "chat_id": CHAT, "text": "hi"})
    core.step()
    quietmode.set_quiet(CHAT, False)
    add_delivery(env, bid, "om_2", {"message_id": "om_2", "chat_id": CHAT, "text": "hi"})
    core.step()
    first, second = (json.loads(x) for x in lines)
    assert first["quiet_hint"] == texts.QUIET_HINT and first["text"] == "hi"
    assert "quiet_hint" not in second


def test_cli_toggles_the_bound_chat(hook_env, monkeypatch, capsys):
    """经真实 `main()` 与真实绑定查询:on/off/status 作用于本 CC 实例绑定的群,真落盘;
    status 只报状态;没绑定 → 报错不写。"""
    env = hook_env
    mod = _load_bridgectl()
    monkeypatch.setattr(mod, "open_db", lambda: env.conn)
    monkeypatch.setattr(mod.procs, "SystemProber", lambda: env.prober)
    monkeypatch.setattr(mod.os, "getppid", lambda: HOOK_PID)
    bid = env.make_binding(status="active")

    def run(*argv):
        monkeypatch.setattr(_sys, "argv", ["bridgectl", *argv])
        with pytest.raises(SystemExit) as ei:
            mod.main()
        return json.loads(capsys.readouterr().out), ei.value.code

    res, code = run("quiet", "on")
    assert code == 0 and res["quiet"] is True and res["note"] == texts.QUIET_ON_NOTE
    assert quietmode.is_quiet(CHAT) is True
    res, _ = run("quiet", "status")
    assert res["quiet"] is True and "note" not in res
    res, _ = run("quiet", "off")
    assert res["quiet"] is False and quietmode.is_quiet(CHAT) is False

    env.conn.execute("UPDATE bindings SET status='closed', close_reason='user_unbind' "
                     "WHERE binding_id=?", (bid,))
    res, code = run("quiet", "on")
    assert code != 0 and res["ok"] is False
    assert quietmode.is_quiet(CHAT) is False


def test_bind_to_quiet_chat_tells_agent(hook_env):
    """重绑到开着静默的群:bind 返回的横幅要说清输出不会自动转发,别让 agent 以为会进群。"""
    env = hook_env
    quietmode.set_quiet(CHAT, True)
    res = ctl.bind_prepare(env.conn, env.cfg, env.clock, env.prober, chat_id=CHAT,
                           chat_name="g", cwd="/tmp/x", start_pid=HOOK_PID)
    assert res["banner"] == texts.BIND_BANNER_QUIET
