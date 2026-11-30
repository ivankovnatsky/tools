import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

PACKAGES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packages")
SOURCE = os.path.join(PACKAGES, "agent-sessions", "agent-sessions.py")


def load():
    spec = importlib.util.spec_from_file_location("agent_sessions", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


LONG = "word " * 2000  # over the old 4000-char cut
PNG = "iVBORw0KGgo" * 100


def claude_parent(session_dir_name, entrypoint="cli"):
    base = {
        "sessionId": session_dir_name,
        "cwd": "/work/repo",
        "gitBranch": "main",
        "entrypoint": entrypoint,
    }
    return [
        {"type": "ai-title", "aiTitle": "Fix the thing"},
        {
            **base,
            "type": "user",
            "timestamp": "2026-11-01T10:00:00.000Z",
            "message": {
                "role": "user",
                "content": "please fix <system-reminder>noise</system-reminder>" + LONG,
            },
        },
        {
            **base,
            "type": "assistant",
            "timestamp": "2026-11-01T10:00:01.000Z",
            "message": {
                "model": "claude-x",
                "content": [
                    {"type": "thinking", "thinking": "let me think"},
                    {"type": "thinking", "thinking": "", "signature": "abc"},
                    {"type": "text", "text": "On it."},
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Bash",
                        "input": {"command": "ls\npwd", "description": "List"},
                    },
                ],
            },
        },
        {
            **base,
            "type": "user",
            "timestamp": "2026-11-01T10:00:02.000Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [
                            {"type": "text", "text": "a.txt\n```\nfenced\n```"},
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": PNG,
                                },
                            },
                        ],
                    }
                ]
            },
        },
        {
            **base,
            "type": "assistant",
            "timestamp": "2026-11-01T10:00:03.000Z",
            "message": {
                "model": "claude-x",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Agent",
                        "input": {"description": "Explore"},
                    }
                ],
            },
        },
        {
            **base,
            "type": "user",
            "timestamp": "2026-11-01T10:00:04.000Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t2",
                        "content": "<persisted-output>\nOutput too large. Full output saved to: "
                        "/x/.claude/projects/p/s/tool-results/big.txt\nPreview\n</persisted-output>",
                    }
                ]
            },
        },
        {
            "type": "attachment",
            "timestamp": "2026-11-01T10:00:05.000Z",
            "attachment": {
                "type": "queued_command",
                "prompt": "also this",
                "commandMode": "prompt",
                "origin": {"kind": "human"},
            },
        },
        {
            "type": "attachment",
            "timestamp": "2026-11-01T10:00:05.000Z",
            "attachment": {"type": "skill_listing", "content": "LISTING"},
        },
        {
            "type": "system",
            "subtype": "compact_boundary",
            "timestamp": "2026-11-01T10:00:06.000Z",
            "compactMetadata": {"trigger": "auto", "preTokens": 5},
        },
        {
            **base,
            "type": "user",
            "isCompactSummary": True,
            "timestamp": "2026-11-01T10:00:07.000Z",
            "message": {"content": "SUMMARY TEXT"},
        },
        {
            **base,
            "type": "user",
            "timestamp": "2026-11-01T10:00:08.000Z",
            "message": {
                "content": "<command-name>/model</command-name>\n<command-args>opus</command-args>"
            },
        },
        {
            **base,
            "type": "user",
            "timestamp": "2026-11-01T10:00:09.000Z",
            "message": {
                "content": "<task-notification><status>completed</status></task-notification>"
            },
        },
        {
            **base,
            "type": "assistant",
            "timestamp": "2026-11-01T10:00:10.000Z",
            "message": {"model": "claude-y", "content": [{"type": "text", "text": "Done."}]},
        },
    ]


@unittest.skipUnless(os.path.isfile(SOURCE), "packages/ not in this source tree")
class AgentSessionsTest(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.tmp = Path(tempfile.mkdtemp())
        self.raw = self.tmp / "raw"
        self.md = self.tmp / "md"
        self.config = self.tmp / "config.json"
        self.set_full(True)

    def set_full(self, full=None):
        config = {"dir": str(self.tmp), "sources": {}}
        if full is not None:
            config["full"] = full
        self.config.write_text(json.dumps(config))

    def run_main(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.m.main(str(self.config))
        self.assertNotIn("agent-sessions: /", out.getvalue())  # no per-file errors
        return out.getvalue()

    def files(self, agent):
        return sorted((self.md / agent).rglob("*.md"))

    def write_claude(self):
        proj = self.raw / "claude" / "p"
        jsonl(proj / "s.jsonl", claude_parent("s"))
        (proj / "s" / "tool-results").mkdir(parents=True)
        (proj / "s" / "tool-results" / "big.txt").write_text("FULL PERSISTED OUTPUT")
        sub = proj / "s" / "subagents"
        jsonl(
            sub / "agent-abc.jsonl",
            [
                {
                    "type": "user",
                    "isSidechain": True,
                    "timestamp": "2026-11-01T10:00:03.500Z",
                    "message": {"content": "explore it"},
                },
                {
                    "type": "assistant",
                    "isSidechain": True,
                    "timestamp": "2026-11-01T10:00:03.600Z",
                    "message": {
                        "model": "claude-z",
                        "content": [{"type": "text", "text": "Explored."}],
                    },
                },
            ],
        )
        (sub / "agent-abc.meta.json").write_text(
            json.dumps({"agentType": "Explore", "description": "Explore", "toolUseId": "t2"})
        )
        jsonl(proj / "headless.jsonl", claude_parent("headless", entrypoint="sdk-cli"))

    def test_claude_full_transcript(self):
        self.write_claude()
        self.run_main()
        sub, parent = self.files("claude")  # "-agent-" sorts before ".md"
        self.assertTrue(sub.name.endswith("-agent-abc.md"))
        self.assertEqual(parent.name, "2026-11-01-s.md")
        text = parent.read_text()
        self.assertIn("format: 2", text.splitlines()[1])
        self.assertIn('models: ["claude-x", "claude-y"]', text)
        self.assertIn('branch: "main"', text)
        self.assertIn('ended: "2026-11-01T10:00:10Z"', text)
        self.assertIn(LONG.strip(), text)
        self.assertNotIn("noise", text)
        self.assertIn("let me think", text)
        self.assertEqual(text.count("<summary>Thinking"), 1)
        self.assertIn("### Tool: Bash", text)
        self.assertIn("````\na.txt\n```\nfenced\n```", text)
        self.assertIn("[image: image/png, ", text)
        self.assertIn("FULL PERSISTED OUTPUT", text)
        self.assertIn(f"Subagent transcript: [Explore]({sub.name})", text)
        self.assertIn(f"- [Explore]({sub.name})", text)
        self.assertIn("## User (queued)", text)
        self.assertNotIn("LISTING", text)
        self.assertIn("## Conversation compacted (auto, 5 tokens before)", text)
        self.assertIn("SUMMARY TEXT", text)
        self.assertIn("/model opus", text)
        self.assertIn("## Notification", text)
        subtext = sub.read_text()
        self.assertIn(f"Subagent of [s]({parent.name})", subtext)
        self.assertIn("Explored.", subtext)
        self.assertIn('subagent: "Explore"', subtext)

    def test_incremental_and_format_rerender(self):
        self.write_claude()
        self.assertIn("wrote 2 files", self.run_main())
        self.assertIn("wrote 0 files", self.run_main())
        parent = self.files("claude")[1]
        mtime = parent.stat().st_mtime
        parent.write_text("---\nformat: 1\n---\n")
        os.utime(parent, (mtime, mtime))
        self.assertIn("wrote 1 files", self.run_main())
        self.assertIn("format: 2", parent.read_text())

    def write_codex(self):
        day = self.raw / "codex" / "2026" / "11" / "01"
        meta = {
            "id": "P",
            "cwd": "/work",
            "timestamp": "2026-11-01T09:00:00Z",
            "originator": "codex-tui",
            "source": "cli",
            "git": {"branch": "dev"},
        }
        jsonl(
            day / "rollout-P.jsonl",
            [
                {"type": "session_meta", "payload": meta},
                {"type": "turn_context", "payload": {"model": "gpt-x"}},
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T09:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "# AGENTS.md instructions\nnoise"}
                        ],
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T09:00:02Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hello"}],
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T09:00:03Z",
                    "payload": {
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "**Planning**"}],
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T09:00:03Z",
                    "payload": {"type": "reasoning", "summary": [], "encrypted_content": "gAAA"},
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T09:00:04Z",
                    "payload": {
                        "type": "function_call",
                        "name": "spawn_agent",
                        "namespace": "collaboration",
                        "arguments": '{"task_name": "review"}',
                        "call_id": "c1",
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T09:00:05Z",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "c1",
                        "output": '{"task_name":"/root/review"}',
                    },
                },
            ],
        )
        child_meta = {
            **meta,
            "id": "C",
            "originator": "codex-tui",
            "source": {
                "subagent": {
                    "thread_spawn": {"parent_thread_id": "P", "agent_path": "/root/review"}
                }
            },
        }
        jsonl(
            day / "rollout-C.jsonl",
            [
                {"type": "session_meta", "payload": child_meta},
                {"type": "session_meta", "payload": meta},
                {
                    "type": "response_item",
                    "metadata": {"inherited_user_message": True},
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hello"}],
                    },
                },
                {  # inherited too, but not flagged: the marker below decides
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "parent reply"}],
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "developer",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "You are now a newly spawned child agent.",
                            }
                        ],
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T09:00:06Z",
                    "payload": {
                        "type": "custom_tool_call",
                        "name": "exec",
                        "input": "run()",
                        "call_id": "c2",
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T09:00:07Z",
                    "payload": {
                        "type": "custom_tool_call_output",
                        "call_id": "c2",
                        "output": [{"type": "input_text", "text": "child output"}],
                    },
                },
            ],
        )
        jsonl(
            day / "rollout-E.jsonl",
            [{"type": "session_meta", "payload": {**meta, "id": "E", "originator": "codex_exec"}}],
        )

    def test_codex_child_thread(self):
        self.write_codex()
        self.run_main()
        files = {f.name: f.read_text() for f in self.files("codex")}
        self.assertEqual(sorted(files), ["2026-11-01-C.md", "2026-11-01-P.md"])
        parent, child = files["2026-11-01-P.md"], files["2026-11-01-C.md"]
        self.assertNotIn("AGENTS.md", parent)
        self.assertIn("**Planning**", parent)
        self.assertEqual(parent.count("<summary>Thinking"), 1)
        self.assertIn("### Tool: collaboration.spawn_agent", parent)
        self.assertIn("Subagent transcript: [/root/review](2026-11-01-C.md)", parent)
        self.assertIn('branch: "dev"', parent)
        self.assertIn('models: ["gpt-x"]', parent)
        self.assertIn("Subagent of [P](2026-11-01-P.md)", child)
        self.assertIn("2 items inherited", child)
        self.assertNotIn("parent reply", child)
        self.assertIn("child output", child)
        self.assertNotIn("hello", child)

    def test_pi(self):
        jsonl(
            self.raw / "pi" / "--work--" / "s.jsonl",
            [
                {
                    "type": "session",
                    "id": "pi1",
                    "cwd": "/work",
                    "timestamp": "2026-11-02T08:00:00Z",
                },
                {"type": "model_change", "modelId": "m1"},
                {
                    "type": "message",
                    "timestamp": "2026-11-02T08:00:01Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
                },
                {
                    "type": "message",
                    "timestamp": "2026-11-02T08:00:02Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "hmm"},
                            {
                                "type": "toolCall",
                                "id": "x",
                                "name": "read",
                                "arguments": {"path": "a"},
                            },
                        ],
                    },
                },
                {
                    "type": "message",
                    "timestamp": "2026-11-02T08:00:03Z",
                    "message": {
                        "role": "toolResult",
                        "toolCallId": "x",
                        "toolName": "read",
                        "content": [{"type": "image", "data": PNG, "mimeType": "image/png"}],
                    },
                },
            ],
        )
        self.run_main()
        (f,) = self.files("pi")
        text = f.read_text()
        self.assertIn("### Tool: read", text)
        self.assertIn("Result (read)", text)
        self.assertIn("[image: image/png, ", text)
        self.assertIn("hmm", text)
        self.assertIn('models: ["m1"]', text)

    def test_grok(self):
        d = self.raw / "grok" / "%2Fwork" / "g1"

        def up(kind, **kw):
            return {"timestamp": 1793000000, "params": {"update": {"sessionUpdate": kind, **kw}}}

        jsonl(
            d / "updates.jsonl",
            [
                up(
                    "user_message_chunk",
                    content={"type": "text", "text": "<environment_context>EN"},
                ),
                up(
                    "user_message_chunk",
                    content={"type": "text", "text": "VNOISE</environment_context>"},
                ),
                up("user_message_chunk", content={"type": "text", "text": "do "}),
                up("user_message_chunk", content={"type": "text", "text": "it"}),
                up("agent_thought_chunk", content={"type": "text", "text": "thinking"}),
                up("tool_call", toolCallId="k", title="read_file", rawInput={"target_file": "a"}),
                up(
                    "tool_call_update",
                    toolCallId="k",
                    content=[{"type": "content", "content": {"type": "text", "text": "partial"}}],
                ),
                up(
                    "tool_call_update",
                    toolCallId="k",
                    status="completed",
                    content=[{"type": "content", "content": {"type": "text", "text": "final"}}],
                ),
                up("tool_call", toolCallId="w", title="web_search", rawInput={"q": "x"}),
                up(
                    "tool_call_update",
                    toolCallId="w",
                    status="completed",
                    rawOutput={"hits": ["RAWHIT"]},
                ),
                up("hook_execution", runs=[]),
                up("agent_message_chunk", content={"type": "text", "text": "done"}),
            ],
        )
        (d / "summary.json").write_text(
            json.dumps(
                {
                    "info": {"id": "g1", "cwd": "/work"},
                    "created_at": "2026-11-03T00:00:00Z",
                    "current_model_id": "grok-x",
                }
            )
        )
        h = self.raw / "grok" / "%2Fwork" / "g2"
        jsonl(
            h / "updates.jsonl", [up("user_message_chunk", content={"type": "text", "text": "x"})]
        )
        (h / "summary.json").write_text(
            json.dumps({"info": {"id": "g2"}, "session_kind": "headless"})
        )
        self.run_main()
        (f,) = self.files("grok")
        text = f.read_text()
        self.assertIn("do it", text)
        self.assertIn("final", text)
        self.assertNotIn("partial", text)
        self.assertEqual(text.count("Result (read_file)"), 1)
        self.assertIn('models: ["grok-x"]', text)
        self.assertIn("RAWHIT", text)
        self.assertNotIn("VNOISE", text)

    def test_summary_is_the_default(self):
        self.set_full()
        self.write_claude()
        self.assertIn("wrote 1 files", self.run_main())  # no subagent, no headless
        (f,) = self.files("claude")
        self.assertEqual(f.name, "2026-11-01-s.md")
        text = f.read_text()
        self.assertEqual(text.splitlines()[1], 'agent: "claude"')
        self.assertNotIn("format:", text)
        self.assertIn("## user\n\nplease fix", text)
        self.assertIn("## assistant\n\nOn it.", text)
        self.assertIn("[truncated]", text)
        self.assertNotIn(LONG.strip(), text)
        self.assertNotIn("noise", text)
        self.assertNotIn("let me think", text)
        self.assertNotIn("Tool", text)
        self.assertNotIn("FULL PERSISTED OUTPUT", text)

    def test_summary_codex_child_keeps_parent(self):
        self.set_full(False)
        self.write_codex()
        self.run_main()
        files = {f.name: f.read_text() for f in self.files("codex")}
        self.assertEqual(sorted(files), ["2026-11-01-C.md", "2026-11-01-P.md"])
        self.assertIn('session: "P"', files["2026-11-01-P.md"])
        self.assertIn('session: "C"', files["2026-11-01-C.md"])

    def test_switching_modes_rerenders(self):
        self.write_claude()
        self.assertIn("wrote 2 files", self.run_main())
        parent = self.files("claude")[1]
        self.set_full(False)
        self.assertIn("wrote 1 files", self.run_main())
        self.assertNotIn("format:", parent.read_text())
        self.assertIn("wrote 0 files", self.run_main())
        self.set_full(True)
        self.assertIn("wrote 1 files", self.run_main())  # subagent file is current
        self.assertIn("format: 2", parent.read_text().splitlines()[1])

    def test_summary_drops_full_file_it_would_not_write(self):
        proj = self.raw / "claude" / "p"
        jsonl(
            proj / "c.jsonl",
            [
                {
                    "type": "user",
                    "sessionId": "c",
                    "cwd": "/work",
                    "timestamp": "2026-11-01T10:00:00Z",
                    "message": {
                        "content": "<command-name>/model</command-name>"
                        "<command-args>opus</command-args>"
                    },
                }
            ],
        )
        self.run_main()
        (f,) = self.files("claude")
        self.assertIn("format: 2", f.read_text())
        self.set_full(False)
        self.run_main()
        self.assertEqual(self.files("claude"), [])

    def test_bad_grok_lines_do_not_stop_the_run(self):
        d = self.raw / "grok" / "%2Fwork" / "g1"
        d.mkdir(parents=True)
        (d / "updates.jsonl").write_text(
            json.dumps({"params": {"update": "subagent_spawned"}}) + "\n"
        )
        (d / "summary.json").write_text(
            json.dumps({"info": {"id": "g1", "cwd": "/work"}, "created_at": 1})
        )
        self.assertIn("wrote 0 files", self.run_main_errors())

    def run_main_errors(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.m.main(str(self.config))
        return out.getvalue()

    def test_full_must_be_bool(self):
        self.config.write_text(json.dumps({"dir": str(self.tmp), "full": "yes"}))
        with self.assertRaises(SystemExit):
            self.run_main()

    def test_persisted_only_for_the_wrapper(self):
        d = self.tmp / "s"
        (d / "tool-results").mkdir(parents=True)
        (d / "tool-results" / "x.txt").write_text("FULL")
        wrapper = (
            "<persisted-output>\nFull output saved to: /a/tool-results/x.txt\n</persisted-output>"
        )
        self.assertEqual(self.m.persisted(wrapper, d), "FULL")
        quoted = "my notes\n" + wrapper + "\nmore"
        self.assertEqual(self.m.persisted(quoted, d), quoted)


if __name__ == "__main__":
    unittest.main()
