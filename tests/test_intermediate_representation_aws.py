import dataclasses
from unittest import TestCase

import pytest

from blueair_api import intermediate_representation_aws as ir


class SensorHistoryTest(TestCase):
    def test_history_simple(self) -> None:
        sh = ir.SensorHistory(
            [
                {
                    "datapoints": [
                        ["1", "4", "5", "6", "42", None, "51", "27", "87"],
                        ["3", "1", "2", "3", "43", None, "50", "24", "91"],
                    ],
                    "sensors": ["pm1", "pm2_5", "pm10", "tVOC", "hcho", "h", "t", "fsp0"],
                    "start": "1746401990",
                    "end": "1746409190",
                    "did": "1d528642-56a9",
                }
            ]
        )
        assert sh[0].timestamp == 1
        assert sh[0].values == {
            "pm1": 4,
            "pm2_5": 5,
            "pm10": 6,
            "tVOC": 42,
            "h": 51,
            "t": 27,
            "fsp0": 87,
        }
        assert sh[1].timestamp == 3
        assert sh[1].values == {
            "pm1": 1,
            "pm2_5": 2,
            "pm10": 3,
            "tVOC": 43,
            "h": 50,
            "t": 24,
            "fsp0": 91,
        }

        assert sh.to_latest().timestamp == 3


class SensorPackTest(TestCase):
    def test_simple(self) -> None:
        sp = ir.SensorPack(
            [
                {"n": "v", "t": 1, "v": 1},
                {"n": "vb", "t": 2, "vb": True},
                {"n": "vs", "t": 3, "vs": "s"},
                {"n": "vd", "t": 4, "vd": "MTIzCg=="},  # b'123\n'
                {"n": "no_t", "v": 1},
                {"n": "no_s", "v": 1},
                {"n": "s", "v": 1, "s": 2},
                {"n": "u", "v": 1, "u": "unit"},
                {"n": "no_u", "v": 1},
            ]
        )

        latest = sp.to_latest()

        assert latest["v"].timestamp == 1
        assert latest["v"].value == 1
        assert isinstance(latest["v"].value, float)

        assert latest["vb"].timestamp == 2
        assert latest["vb"].value is True
        assert isinstance(latest["vb"].value, bool)

        assert latest["vs"].timestamp == 3
        assert latest["vs"].value == "s"
        assert isinstance(latest["vs"].value, str)

        assert latest["vd"].timestamp == 4
        assert latest["vd"].value == b"123\n"
        assert isinstance(latest["vd"].value, bytes)

        assert latest["no_t"].timestamp is None

        assert latest["no_s"].integral is None
        assert latest["s"].integral == 2
        assert latest["s"].value == 1

        assert latest["no_u"].unit is None
        assert latest["u"].unit == "unit"

    def test_to_latest_missing_t1_none(self) -> None:
        sp = ir.SensorPack(
            [
                {"n": "missing_t", "t": 1, "v": 1},
                {"n": "missing_t", "v": 2},
            ]
        )

        latest = sp.to_latest()
        assert latest["missing_t"].value == 2

    def test_to_latest_missing_t_none_none(self) -> None:
        sp = ir.SensorPack(
            [
                {"n": "missing_t", "v": 1},
                {"n": "missing_t", "v": 2},
            ]
        )

        latest = sp.to_latest()
        assert latest["missing_t"].value == 2

    def test_to_latest_missing_t_none1(self) -> None:
        sp = ir.SensorPack(
            [
                {"n": "missing_t", "v": 1},
                {"n": "missing_t", "t": 1, "v": 2},
            ]
        )

        latest = sp.to_latest()
        assert latest["missing_t"].value == 2

    def test_to_latest_reversed_order(self) -> None:
        sp = ir.SensorPack(
            [
                {"n": "missing_t", "t": 2, "v": 2},
                {"n": "missing_t", "t": 1, "v": 1},
            ]
        )

        latest = sp.to_latest()
        assert latest["missing_t"].value == 2

    def test_vj_null_string(self) -> None:
        """Alarm fields with vj='null' should parse without crashing."""
        sp = ir.SensorPack(
            [
                {"n": "alarm1", "vj": "null", "t": 100},
            ]
        )
        latest = sp.to_latest()
        assert latest["alarm1"].value == "null"

    def test_vj_alarm_dict(self) -> None:
        """Alarm fields with vj=dict should skip the dict and not crash."""
        alarm_obj: ir.MappingType = {
            "n": "Alarm",
            "e": True,
            "t": 25200,
            "l": True,
            "ld": 30,
            "s": 0,
            "v": 50,
            "r": 31,
        }
        sp = ir.SensorPack(
            [
                {"n": "alarm1", "vj": alarm_obj, "t": 200},
            ]
        )
        latest = sp.to_latest()
        # The dict is skipped by the non-scalar guard, so value stays None.
        assert latest["alarm1"].value is None

    def test_mixed_scalar_and_non_scalar(self) -> None:
        """Records with both scalar and non-scalar fields parse correctly."""
        sp = ir.SensorPack(
            [
                {"n": "fanspeed", "v": 51, "t": 100},
                {"n": "alarm1", "vj": {"n": "Alarm", "e": True}, "t": 100},
                {"n": "standby", "vb": False, "t": 100},
            ]
        )
        latest = sp.to_latest()
        assert latest["fanspeed"].value == 51
        assert latest["standby"].value is False
        assert latest["alarm1"].value is None


class QueryJsonTest(TestCase):
    def test_mapping_one(self) -> None:
        assert ir.query_json({"a": 0}, "a") == 0

    def test_mapping_two(self) -> None:
        assert ir.query_json({"a": {"b": 0}}, "a.b") == 0

    def test_sequence(self) -> None:
        assert ir.query_json([{"a": 1}], "0.a") == 1

    def test_none(self) -> None:
        # last segment not found produces None.
        assert ir.query_json([{"a": 1}], "0.r") is None

    def test_scalar_error(self) -> None:
        with pytest.raises(KeyError):
            ir.query_json(3, "0.r")

    def test_key_error(self) -> None:
        with pytest.raises(KeyError):
            # intermediate segment not found produces KeyError
            ir.query_json({"a": {"b": 3}}, "r.b")


@dataclasses.dataclass
class FakeObjectType:
    a: str
    extra_fields: ir.MappingType


class ParseJsonTest(TestCase):
    def test_mapping_one(self) -> None:
        d = ir.parse_json(
            FakeObjectType,
            {
                "one": {"a": "1", "e": 1},
                "two": {"a": "2", "e": 2},
            },
        )
        assert d == {
            "one": FakeObjectType(a="1", extra_fields={"e": 1}),
            "two": FakeObjectType(a="2", extra_fields={"e": 2}),
        }

    def test_missing_name_falls_back_to_key(self) -> None:
        d = ir.parse_json(
            ir.Sensor,
            {"rt5s": {"i": 0, "e": False, "fe": True, "ot": "RT5s", "tn": "t", "ttl": -1}},
        )
        assert d["rt5s"].n == "rt5s"
        assert d["rt5s"].tf is None

    def test_missing_required_field_falls_back_to_none(self) -> None:
        d = ir.parse_json(FakeObjectType, {"one": {"e": 1}})
        assert d == {"one": FakeObjectType(a=None, extra_fields={"e": 1})}  # type: ignore[arg-type]
