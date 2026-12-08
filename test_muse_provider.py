"""Muse (Meta Model API) as a reader provider — mocked HTTP, no network.

The Muse lane speaks the Anthropic Messages shape at api.meta.ai. These tests
prove: the request is built right, a good reply parses into the same signal
dict every other provider returns, a failure falls through to OpenAI with the
reason kept, a missing key degrades to the old order, and the env-var key
(MODEL_API_KEY) works. Nothing here can place an order: validate() still has
the final say, and one test proves a hallucinated Muse read is refused.
"""
import os
import unittest
from unittest import mock

import ai_reader
import observer_providers as p


def muse_reply(payload_text, usage=None, stop_reason="end_turn"):
    resp = mock.Mock()
    resp.status_code = 200
    resp.json.return_value = {
        "content": [{"type": "text", "text": payload_text}],
        "stop_reason": stop_reason,
        "usage": usage or {"input_tokens": 2000,
                           "cache_read_input_tokens": 500,
                           "output_tokens": 300},
    }
    return resp


def muse_error(code, message):
    resp = mock.Mock()
    resp.status_code = code
    resp.json.return_value = {"error": {"message": message}}
    return resp


GOOD_JSON = ('{"action": "OPEN", "instrument": "option", "ticker": "TSLA", '
             '"side": "PUT", "strike": 357.5, "expiry": "0DTE", '
             '"price": 1.42, "qty": null, "confidence": 0.9}')


def cfg(muse=True, openai=True, gemini=False):
    keys = {}
    if muse:
        keys["muse"] = "LLM_test"
    if openai:
        keys["openai"] = "sk-test"
    if gemini:
        keys["gemini"] = "g-test"
    return {"ai_provider_keys": keys,
            "context_observer": {"enabled": True},
            "execution": {"ai_reader": {"api_key": "",
                                        "billing_blocked": True}}}


class MuseRequestShape(unittest.TestCase):
    def setUp(self):
        p._cooldown.clear()

    def test_parses_a_signal_and_stamps_provider_model_cost(self):
        with mock.patch.object(p._session(), "post",
                               return_value=muse_reply(GOOD_JSON)) as post:
            out, _ms = p.read_signal("SYS", "PROMPT", cfg())
        self.assertEqual(out["_provider"], "muse")
        self.assertEqual(out["_model"], "muse-spark-1.3")
        self.assertEqual(out["ticker"], "TSLA")
        # (1500 fresh * $4 + 500 cached * $0.20 + 300 out * $20) / 1M
        self.assertAlmostEqual(out["_cost_usd"], 0.0121, places=6)
        url = post.call_args.args[0]
        self.assertEqual(url, "https://api.meta.ai/v1/messages")
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer LLM_test")
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["model"], "muse-spark-1.3")
        # System rides as a cacheable block (12/6 latency S7).
        self.assertEqual(body["system"],
                         [{"type": "text", "text": "SYS",
                           "cache_control": {"type": "ephemeral"}}])
        self.assertEqual(body["messages"][0]["content"], "PROMPT")

    def test_image_blocks_use_anthropic_base64_shape(self):
        with mock.patch.object(p._session(), "post",
                               return_value=muse_reply(GOOD_JSON)) as post:
            out, _ms = p.read_image("SYS", "PROMPT",
                                    [("image/png", "QUJD")], cfg())
        self.assertEqual(out["_provider"], "muse")
        content = post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertEqual(content[0]["type"], "image")
        self.assertEqual(content[0]["source"]["media_type"], "image/png")
        self.assertEqual(content[0]["source"]["data"], "QUJD")
        self.assertEqual(content[1]["type"], "text")

    def test_truncated_reply_is_incomplete_not_a_signal(self):
        with mock.patch.object(
                p._session(), "post",
                return_value=muse_reply(GOOD_JSON, stop_reason="max_tokens")):
            out, _ms = p.read_signal("SYS", "PROMPT", cfg(openai=False))
        self.assertEqual(out["_error"], "all_providers_unavailable")
        self.assertEqual(out["_attempts"][0]["error"],
                         "incomplete_or_invalid_json")


class MuseFallThrough(unittest.TestCase):
    def setUp(self):
        p._cooldown.clear()

    def test_billing_error_keeps_reason_and_falls_through(self):
        openai_ok = mock.Mock()
        openai_ok.status_code = 200
        openai_ok.json.return_value = {
            "status": "completed",
            "output": [{"content": [{"type": "output_text",
                                     "text": GOOD_JSON}]}],
            "usage": {}}
        with mock.patch.object(
                p._session(), "post",
                side_effect=[muse_error(402, "insufficient credit"),
                             openai_ok]) as post:
            out, _ms = p.read_signal("SYS", "PROMPT", cfg())
        self.assertEqual(post.call_count, 2)
        self.assertEqual(out["_provider"], "openai")
        self.assertEqual(out["_attempts"][0]["provider"], "muse")
        self.assertIn("HTTP_402: insufficient credit",
                      out["_attempts"][0]["error"])
        # 402 parks the provider on the long cooldown, reason and all.
        self.assertIn(("muse", "muse-spark-1.3", False), p._cooldown)

    def test_missing_key_degrades_to_the_old_order(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(p, "request",
                                   return_value={"action": "NONE"}) as call:
                out, _ms = p.read_signal("SYS", "PROMPT", cfg(muse=False))
        self.assertEqual(call.call_args.args[0], "openai")
        self.assertEqual(out["_attempts"][0],
                         {"provider": "muse", "error": "missing_key"})

    def test_env_key_alone_makes_the_lane_available(self):
        with mock.patch.dict(os.environ, {"MODEL_API_KEY": "LLM_env"}):
            self.assertTrue(p.providers_available(cfg(muse=False,
                                                      openai=False)))
            with mock.patch.object(p._session(), "post",
                                   return_value=muse_reply(GOOD_JSON)) as post:
                out, _ms = p.read_signal("SYS", "PROMPT",
                                         cfg(muse=False, openai=False))
        self.assertEqual(out["_provider"], "muse")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"],
                         "Bearer LLM_env")

    def test_no_key_anywhere_is_off(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(p.providers_available(
                cfg(muse=False, openai=False)))


class MuseThroughTheGuard(unittest.TestCase):
    """End to end through ai_reader: Muse reads, validate() decides."""

    def setUp(self):
        p._cooldown.clear()

    def test_a_literal_muse_read_clears_validate(self):
        with mock.patch.object(p._session(), "post",
                               return_value=muse_reply(GOOD_JSON)):
            out = ai_reader.read_signal("TSLA 357.5P 1.42", ["TSLA"], cfg())
        ok, why, cleaned = ai_reader.validate(out, "TSLA 357.5P 1.42",
                                              ["TSLA"])
        self.assertTrue(ok, why)
        self.assertEqual(cleaned["ticker"], "TSLA")
        self.assertEqual(out["_provider"], "muse")

    def test_a_hallucinated_muse_read_is_refused(self):
        bad = GOOD_JSON.replace('"TSLA"', '"AAPL"')
        with mock.patch.object(p._session(), "post",
                               return_value=muse_reply(bad)):
            out = ai_reader.read_signal("TSLA 357.5P 1.42", ["TSLA"], cfg())
        ok, why, cleaned = ai_reader.validate(out, "TSLA 357.5P 1.42",
                                              ["TSLA"])
        self.assertFalse(ok)
        self.assertIsNone(cleaned)
        self.assertIn("AAPL", why)


class NumInTextRegression(unittest.TestCase):
    """9/15 audit: "%g" flipped big numbers to scientific notation and a real
    call was refused. The literal check must render plain digits."""

    def test_large_numbers_match_literally(self):
        self.assertTrue(ai_reader._num_in_text(1500000, "SPX 1500000 level"))
        self.assertTrue(ai_reader._num_in_text(357.5, "TSLA 357.5P"))
        self.assertTrue(ai_reader._num_in_text(2.42, "filled 2.42"))
        self.assertFalse(ai_reader._num_in_text(999, "TSLA 357.5P"))


if __name__ == "__main__":
    unittest.main()


class GuardHolesClosed(unittest.TestCase):
    """12/6 audit: the literal guard had three holes that reached orders —
    expiry, side, and the action itself were never checked against the text,
    and confidence failed open. Each test is the reproduced exploit."""

    def test_hallucinated_expiry_is_dropped_not_traded(self):
        read = {"action": "OPEN", "instrument": "option", "ticker": "SPY",
                "side": "CALL", "strike": 600, "expiry": "12/25/2027",
                "price": None, "confidence": 0.9}
        ok, why, cleaned = ai_reader.judge(read, "in SPY 600 calls here",
                                           ["SPY"])
        self.assertTrue(ok, why)
        self.assertIsNone(cleaned["expiry"])  # dateless path decides

    def test_literal_expiry_survives(self):
        read = {"action": "OPEN", "instrument": "option", "ticker": "SPY",
                "side": "CALL", "strike": 600, "expiry": "0DTE",
                "price": None, "confidence": 0.9}
        ok, why, cleaned = ai_reader.judge(read, "SPY 600c 0DTE in",
                                           ["SPY"])
        self.assertTrue(ok, why)
        self.assertEqual(cleaned["expiry"], "0DTE")

    def test_side_flip_against_the_text_is_refused(self):
        read = {"action": "OPEN", "instrument": "option", "ticker": "SPY",
                "side": "PUT", "strike": 600, "expiry": None,
                "price": None, "confidence": 0.9}
        ok, why, cleaned = ai_reader.judge(read, "in SPY 600 calls here",
                                           ["SPY"])
        self.assertFalse(ok)
        self.assertIn("PUTS", why)

    def test_close_without_exit_words_is_refused(self):
        read = {"action": "CLOSE", "instrument": "option", "ticker": "QQQ",
                "side": None, "strike": None, "expiry": None,
                "price": None, "confidence": 0.9}
        ok, why, cleaned = ai_reader.judge(
            read, "SPY calls looking good, QQQ weak", ["SPY", "QQQ"])
        self.assertFalse(ok)
        self.assertIn("exit words", why)

    def test_close_with_exit_words_passes(self):
        read = {"action": "CLOSE", "instrument": "option", "ticker": "QQQ",
                "side": None, "strike": None, "expiry": None,
                "price": None, "confidence": 0.9}
        ok, why, cleaned = ai_reader.judge(read, "QQQ out here, took profit",
                                           ["QQQ"])
        self.assertTrue(ok, why)

    def test_out_of_range_confidence_is_refused(self):
        read = {"action": "OPEN", "instrument": "option", "ticker": "SPY",
                "side": "CALL", "strike": 600, "expiry": None,
                "price": None, "confidence": 7.5}
        ok, why, cleaned = ai_reader.judge(read, "SPY 600c in", ["SPY"])
        self.assertFalse(ok)
        self.assertIn("not a probability", why)

    def test_decimal_price_no_longer_substring_matches(self):
        self.assertFalse(ai_reader._num_in_text(2.42, "filled at 12.42"))
        self.assertFalse(ai_reader._num_in_text(1.4, "filled at 1.42"))
        self.assertTrue(ai_reader._num_in_text(2.42, "filled at 2.42"))

    def test_unstated_qty_is_dropped(self):
        read = {"action": "OPEN", "instrument": "option", "ticker": "SPY",
                "side": "CALL", "strike": 600, "expiry": None,
                "price": None, "qty": 50, "confidence": 0.9}
        ok, why, cleaned = ai_reader.judge(read, "SPY 600c in", ["SPY"])
        self.assertTrue(ok, why)
        self.assertIsNone(cleaned["qty"])


class LaneBudgetAndCooldowns(unittest.TestCase):
    """12/6 latency work: one clock for the lane, lane-scoped cooldowns."""

    def setUp(self):
        p._cooldown.clear()

    def test_spent_budget_stops_the_lane(self):
        with mock.patch.object(p, "request") as call:
            out, _ms = p._run("SYS", "PROMPT", cfg(), p.DEFAULT_READER_ORDER,
                              None, 400, budget_seconds=0)
        call.assert_not_called()
        self.assertEqual(out["_attempts"][0]["error"], "budget_spent")

    def test_provider_timeout_is_capped_by_remaining_budget(self):
        with mock.patch.object(p, "request",
                               return_value={"action": "NONE"}) as call:
            p._run("SYS", "PROMPT", cfg(), p.DEFAULT_READER_ORDER, None, 400,
                   budget_seconds=10)
        self.assertLessEqual(call.call_args.kwargs["timeout_seconds"], 10)

    def test_vision_cooldown_does_not_park_text(self):
        import time as _t
        p._cooldown[("muse", "muse-spark-1.3", True)] = _t.monotonic() + 900
        with mock.patch.object(p, "request",
                               return_value={"action": "NONE"}) as call:
            out, _ms = p.read_signal("SYS", "PROMPT", cfg())
        self.assertEqual(call.call_args.args[0], "muse")
        self.assertEqual(out["action"], "NONE")

    def test_muse_output_budget_is_floored(self):
        with mock.patch.object(p, "request",
                               return_value={"action": "NONE"}) as call:
            p.read_signal("SYS", "PROMPT", cfg())
        self.assertGreaterEqual(call.call_args.kwargs["output_limit"], 800)
