"""A probe hint round-trips through its wire form: what the broker sends as ``try`` parses back."""

from vramstoker.broker.probe import Hint, ProbeResult


def test_hint_round_trips_through_its_alias():
    hint = Hint(problem="The broker cannot find host.", try_=["Write it as http://<address>:<port>"])

    wire = hint.model_dump(by_alias=True)

    assert wire["try"] == ["Write it as http://<address>:<port>"]
    assert Hint.model_validate(wire).try_ == ["Write it as http://<address>:<port>"]


def test_probe_result_hints_round_trip_through_the_wire_form():
    result = ProbeResult(
        url="http://x:1",
        ok=False,
        steps=[],
        hints=[Hint(problem="Refused.", try_=["Start the service"])],
    )

    parsed = ProbeResult.model_validate(result.model_dump(by_alias=True))

    assert parsed.hints[0].try_ == ["Start the service"]
