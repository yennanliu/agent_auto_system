"""公司提問 on a 104 application form: answered from saved answers, never guessed."""
from src.jobapply.tools import tw104_apply_tool as tool
from src.jobapply.tools import tw104_questions as tq

TRUE_Q = {"index": 0, "label": "本104履歷表所提供之資料均為屬實，如有不實，願負法律責任", "required": True,
          "kind": "choice", "options": ["是", "否"]}
TEXT_Q = {"index": 1, "label": "是否有資料庫開發經驗", "required": True, "kind": "text", "options": []}
OPTIONAL_Q = {"index": 2, "label": "其他想說的話", "required": False, "kind": "text", "options": []}
MULTI_Q = {"index": 3, "label": "可上班地點", "required": True, "kind": "multi",
           "options": ["台北", "新竹", "台中"]}


def test_a_required_question_without_a_saved_answer_is_unanswered():
    answers, unanswered = tq.plan([TRUE_Q, TEXT_Q, OPTIONAL_Q], [])
    assert answers == [] and unanswered == [TRUE_Q["label"], TEXT_Q["label"]]


def test_saved_answers_fill_choice_text_and_multi():
    saved = [("資料均為屬實", "是"), ("資料庫開發經驗", "有，PostgreSQL 與 MySQL"), ("可上班地點", "台北, 新竹")]
    answers, unanswered = tq.plan([TRUE_Q, TEXT_Q, OPTIONAL_Q, MULTI_Q], saved)
    assert unanswered == []
    assert [(a["index"], a["value"]) for a in answers] == [
        (0, "是"), (1, "有，PostgreSQL 與 MySQL"), (3, ["台北", "新竹"])]


def test_a_choice_is_never_matched_loosely():
    # "Yes" is not the option "是"; one unknown city spoils the whole multi answer.
    saved = [("資料均為屬實", "Yes"), ("可上班地點", "台北, 高雄")]
    answers, unanswered = tq.plan([TRUE_Q, MULTI_Q], saved)
    assert answers == [] and unanswered == [TRUE_Q["label"], MULTI_Q["label"]]


def test_text_answers_are_cut_to_104s_limit():
    answers, _ = tq.plan([TEXT_Q], [("資料庫", "x" * 400)])
    assert len(answers[0]["value"]) == tq.MAX_TEXT


def test_unknown_required_widget_is_unanswered_even_with_a_saved_answer():
    q = {"index": 0, "label": "上傳作品", "required": True, "kind": "unknown", "options": []}
    assert tq.plan([q], [("上傳作品", "x")]) == ([], ["上傳作品"])


class _Block:
    def __init__(self, calls, index):
        self.calls, self.index = calls, index

    def locator(self, sel):
        return self

    def filter(self, has_text):
        self._text = has_text
        return self

    @property
    def first(self):
        return self

    def fill(self, value):
        self.calls.append(("fill", self.index, value))

    def click(self, timeout=None):
        self.calls.append(("click", self.index, self._text))


class _Popup:
    def __init__(self, questions):
        self.questions, self.calls = questions, []

    def evaluate(self, _js, _sel):
        return self.questions

    def locator(self, _sel):
        popup = self

        class _All:
            def nth(self, i):
                return _Block(popup.calls, i)
        return _All()


def test_nothing_is_filled_when_any_required_question_is_unanswered():
    popup, logs = _Popup([TRUE_Q, TEXT_Q]), []
    left = tq.answer_company_questions(popup, logs.append, saved=[("資料均為屬實", "是")])
    assert left == [TEXT_Q["label"]] and popup.calls == []


def test_all_answered_fills_the_form_and_reports_nothing_left():
    popup, logs = _Popup([TRUE_Q, TEXT_Q]), []
    left = tq.answer_company_questions(
        popup, logs.append, saved=[("資料均為屬實", "是"), ("資料庫開發經驗", "有")])
    assert left == []
    assert popup.calls == [("click", 0, "是"), ("fill", 1, "有")]
    assert "answered 2 of 2" in logs[0]


def test_a_form_that_cannot_be_read_behaves_as_before():
    class Broken:
        def evaluate(self, *_a):
            raise RuntimeError("closed")
    assert tq.read_questions(Broken()) == []
    assert tq.answer_company_questions(Broken(), lambda _m: None, saved=[]) == []


def test_apply_skips_the_job_before_the_send_click(mocker):
    """The run must not click 確認送出 on a form 104 would refuse."""
    clicked = []

    class _Btn:
        def inner_text(self, timeout=None):
            return "應徵"

        def click(self, timeout=None):
            clicked.append("apply")

    class _Page:
        url = "https://www.104.com.tw/job/abc12"

        def goto(self, *_a, **_k):
            pass

        def wait_for_selector(self, *_a, **_k):
            pass

        def wait_for_timeout(self, _ms):
            pass

    class _Ctx:
        def expect_page(self, timeout=None):
            raise RuntimeError("no popup")   # the form opens in-page

    mocker.patch.object(tool.pacing, "pace")
    mocker.patch.object(tool, "_first_visible", side_effect=lambda _p, sels: (
        clicked.append("send") if sels is tool._CONFIRM_SEND_SELECTORS else None) or _Btn())
    mocker.patch.object(tool, "_fill_cover_letter")
    mocker.patch.object(tool, "answer_company_questions", return_value=["是否有資料庫開發經驗"])
    submitting = mocker.Mock()
    job = {"job_id": "abc12", "url": _Page.url, "title": "後端工程師", "company": "Acme"}
    entry = tool._apply_to_job(_Ctx(), _Page(), job, "", False, lambda _m: None, [], submitting)
    assert entry["status"] == "skipped" and entry["unanswered"] == ["是否有資料庫開發經驗"]
    assert "公司提問" in entry["reason"]
    assert "send" not in clicked            # 確認送出 was never even looked for
    submitting.assert_not_called()          # so the ledger never says "pending"


def test_the_answerer_is_asked_only_for_required_questions_the_saved_answers_miss():
    asked = []

    def ask(label, kind, options):
        asked.append((label, kind, options))
        return {"是否有資料庫開發經驗": "有，使用 PostgreSQL"}.get(label, "")
    answers, unanswered = tq.plan([TRUE_Q, TEXT_Q, OPTIONAL_Q, MULTI_Q], [("資料均為屬實", "是")], ask)
    assert asked == [(TEXT_Q["label"], "text", [])]       # not the saved one, the optional one or the multi
    assert [(a["index"], a["value"]) for a in answers] == [(0, "是"), (1, "有，使用 PostgreSQL")]
    assert unanswered == [MULTI_Q["label"]]


def test_an_answerer_that_declines_raises_or_picks_no_option_leaves_the_question_unanswered():
    def boom(*_a):
        raise RuntimeError("LLM down")
    assert tq.plan([TEXT_Q], [], lambda *_a: "")[1] == [TEXT_Q["label"]]
    assert tq.plan([TEXT_Q], [], boom)[1] == [TEXT_Q["label"]]
    # A choice gets kind "select"; an answer that is not one of the options is dropped.
    kinds = []
    assert tq.plan([TRUE_Q], [], lambda _l, kind, _o: kinds.append(kind) or "Yes")[1] == [TRUE_Q["label"]]
    assert kinds == ["select"]


def test_flow_builds_no_answerer_without_candidate_facts():
    from src.jobapply.flows.tw104_apply_flow import TW104ApplyState, _company_question_answerer
    assert _company_question_answerer(TW104ApplyState(keyword="後端")) == (None, {})
