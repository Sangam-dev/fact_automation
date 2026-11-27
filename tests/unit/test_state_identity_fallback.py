from desktop.state.recognizer import (
    match,
    Observation,
    POPUP,
    WindowView,
)
from desktop.state.states import MatchSpec, StateSpec, StateTable


LOGIN_CLASS = "WindowsForms10.Window.8.app.0.141b42a_r6_ad1"


def login_table() -> StateTable:
    return StateTable(
        process="FACTERPNG.exe",
        states=[
            StateSpec(
                id="01_login",
                match=MatchSpec(
                    auto_id="frmLogin",
                    class_name=LOGIN_CLASS,
                    title_contains="Welcome to FACT ERP.NG",
                ),
            )
        ],
    )


def test_missing_automation_id_uses_exact_class_and_title_fallback() -> None:
    result = match(
        Observation(
            process="FACTERPNG.exe",
            windows=(
                WindowView(
                    title="Welcome to FACT ERP.NG",
                    class_name=LOGIN_CLASS,
                    handle=123,
                ),
            ),
        ),
        login_table(),
    )

    assert result.state_id == "01_login"
    assert "auto_id unavailable" in result.message()


def test_available_wrong_automation_id_is_not_hidden_by_class_fallback() -> None:
    result = match(
        Observation(
            process="FACTERPNG.exe",
            windows=(
                WindowView(
                    title="Welcome to FACT ERP.NG",
                    class_name=LOGIN_CLASS,
                    auto_id="different-window",
                    handle=123,
                ),
            ),
        ),
        login_table(),
    )

    assert result.state_id == POPUP


def test_missing_automation_id_with_wrong_class_stays_unknown() -> None:
    result = match(
        Observation(
            process="FACTERPNG.exe",
            windows=(
                WindowView(
                    title="Welcome to FACT ERP.NG",
                    class_name="#32770",
                    handle=123,
                ),
            ),
        ),
        login_table(),
    )

    assert result.state_id == POPUP
