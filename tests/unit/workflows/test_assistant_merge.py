import itertools

import pytest

from transoria.workflows.assistant.merge import Edit, hunks, marks, merge, rivals

BASE = "莱昂内尔德说她见过莱昂内尔德。"
NAMES = "莱奥内尔德说她见过莱奥内尔德。"
PRONOUN = "莱昂内尔德说他见过莱昂内尔德。"


def test_an_edit_of_two_places_leaves_the_text_between_them_free():
    assert [(start, end) for start, end, _ in hunks(BASE, NAMES)] == [(1, 2), (10, 11)]
    assert not rivals(BASE, NAMES, PRONOUN)
    assert merge(BASE, [NAMES, PRONOUN]) == merge(BASE, [PRONOUN, NAMES]) == "莱奥内尔德说他见过莱奥内尔德。"


@pytest.mark.parametrize(("base", "one", "other", "rival", "merged"), [
    # Two versions of one place: only one can be taken.
    ("他连一根手指都懒得动。", "他连一根手指都动弹不得。", "他连一根手指都动不了。", True, None),
    ("小舟来了。", "小舟也来了。", "小舟就来了。", True, None),                                       # insertions at one point
    # Places beside each other may be one word: never applied together, never retired either.
    ("他愤怒地看着她。", "他愤慨地看着她。", "他恼怒地看着她。", False, None),
    ("他看见一千五百人。", "他看见两千五百人。", "他看见一千六百人。", False, None),
    ("朴智恩笑了。", "白智恩笑了。", "朴智银笑了。", False, None),
    ("Sara smiled.", "Sarah smiled.", "Zara smiled.", False, None),                              # one Latin word
    ("智恩笑了。她挥了手。", "智恩笑了。他挥了手。", "智恩笑了。她招了手。", False, None),
    ("小舟向她挥手。", "小舟向她挥了挥手。", "小周向她挥手。", False, "小周向她挥了挥手。"),        # insertion and replacement
    ("小舟向她挥手。", "小周向她挥手。", "小舟向他挥手。", False, None),                          # one character apart
    # Places further apart are applied together.
    ("小舟慢慢地向她挥手。", "小周慢慢地向她挥手。", "小舟慢慢地向他挥手。", False, "小周慢慢地向他挥手。"),
    ("小舟慢慢地向她挥手。", "小舟向她挥手。", "小舟慢慢地向她招手。", False, "小舟向她招手。"),   # deletion and replacement
    ("他说他不知道。", "她说她不知道。", "他说他不知道！", False, "她说她不知道！"),
    ("Sara and Tom smiled.", "Sarah and Tom smiled.", "Sara and Tim smiled.", False, "Sarah and Tim smiled."),
    (BASE, NAMES, PRONOUN, False, "莱奥内尔德说他见过莱奥内尔德。"),
    (BASE, "莱奥内尔德说她见过莱昂内尔德。", NAMES, False, NAMES),                                # one edit repeats the other's change
    ("小舟向她挥手。", "小周向她挥手。", "小周向她挥手。", False, "小周向她挥手。"),              # identical edits
])
def test_edits_merge_by_the_places_they_change_in_either_order(base, one, other, rival, merged):
    assert merge(base, [one, other]) == merge(base, [other, one]) == merged
    assert rivals(base, one, other) is rivals(base, other, one) is rival


def test_merging_never_depends_on_the_order_of_many_edits():
    base = "莱昂内尔德说她见过莱昂内尔德，然后慢慢地走了。"
    edits = ["莱奥内尔德说她见过莱奥内尔德，然后慢慢地走了。", "莱昂内尔德说他见过莱昂内尔德，然后慢慢地走了。",
             "莱昂内尔德说她见过莱昂内尔德，然后走了。"]
    results = {merge(base, order) for order in itertools.permutations(edits)}
    assert results == {"莱奥内尔德说他见过莱奥内尔德，然后走了。"}


def test_an_unchanged_text_has_no_hunks_and_merges_to_itself():
    assert hunks(BASE, BASE) == () and merge(BASE, []) == BASE and merge(BASE, [BASE, NAMES]) == NAMES


def test_the_same_change_is_told_apart_from_the_same_wording_at_another_spot():
    base = "她对他说了一句，又对他说了一句，然后走了。"
    first, second = "她对她说了一句，又对他说了一句，然后走了。", "她对他说了一句，又对她说了一句，然后走了。"
    assert marks(base, first) != marks(base, second) != marks(base, "她对她说了一句，又对她说了一句，然后走了。")
    # The same change is still the same after another place of the paragraph moved.
    moved = base.replace("然后走了", "然后离开了")
    assert marks(base, second) == marks(moved, second.replace("然后走了", "然后离开了"))
    # A wording passed over for another is recognised over whatever stands there now.
    assert marks("向小舟挥手。", "向小舟摆手。", results=True) == marks("向小舟招手。", "向小舟摆手。", results=True)


@pytest.mark.parametrize(("base", "one", "other", "quote"), [
    ("亚历山大笑了。", "阿历山大笑了。", "亚历山德笑了。", "亚历山大"),
    ("莱昂内尔德来了。", "雷昂内尔德来了。", "莱昂内尔特来了。", "莱昂内尔德"),
    ("他看见一千五百人。", "他看见两千五百人。", "他看见一千五百五十人。", "一千五百"),
])
def test_two_spellings_of_one_quoted_word_are_never_mixed_into_a_third(base, one, other, quote):
    assert merge(base, [Edit(one, (quote,)), Edit(other, (quote,))]) is None
    assert merge(base, [one, Edit(other, (quote,))]) is merge(base, [Edit(one, (quote,)), other]) is None
    assert not rivals(base, one, other)


@pytest.mark.parametrize(("names", "pronoun", "merged"), [
    (("莱昂内尔德说", "莱昂内尔德"), ("她",), True),
    ((BASE[:-1],), ("说她见",), True),
    (("莱昂内尔德说", "莱昂内尔德"), (BASE[:-1],), True),
    # Both quote the whole sentence: nothing tells a name from a word, so it is left to the user.
    ((BASE[:-1],), (BASE[:-1],), False),
])
def test_names_and_the_pronoun_between_them_merge_unless_both_quote_one_stretch(names, pronoun, merged):
    result = "莱奥内尔德说他见过莱奥内尔德。" if merged else None
    assert merge(BASE, [Edit(NAMES, names), Edit(PRONOUN, pronoun)]) == result
    assert merge(BASE, [Edit(PRONOUN, pronoun), Edit(NAMES, names)]) == result


def test_one_change_in_a_run_of_equal_characters_is_found_at_one_place():
    base = "他哈哈笑了，她也哈哈笑了。"
    both, second = "他哈哈哈哈笑了，她也哈哈哈哈笑了。", "他哈哈笑了，她也哈哈哈哈笑了。"
    assert set(hunks(base, second)) <= set(hunks(base, both))
    assert merge(base, [both, second]) == merge(base, [second, both]) == both
    assert hunks("他看了看看她。", "他看了看她。") == hunks("他看了看看她。", "他看看看她。"[:0] + "他看了看她。")
    assert merge("嗯嗯嗯。", ["嗯嗯。", "嗯。"]) is None
    base = "他哈哈哈笑了，她也哈哈哈笑了。"
    both, second = "他哈哈笑了，她也哈哈笑了。", "他哈哈哈笑了，她也哈哈笑了。"
    assert merge(base, [both, second]) == merge(base, [second, both]) == both


def test_repeated_changes_do_not_hide_a_conflict_or_depend_on_input_order():
    # A shorter quote for the same change cannot erase the evidence that both edits concern one name.
    base = "亚历山大笑了。"
    edits = [Edit("阿历山大笑了。", ("亚",)), Edit("阿历山大笑了。", ("亚历山大",)),
             Edit("亚历山德笑了。", ("亚历山大",))]
    assert {merge(base, order) for order in itertools.permutations(edits)} == {None}
    # A change already present in the other edit needs no second application, even at close quarters.
    both = "他和他在这里。"
    assert {merge("她和她在这里。", order) for order in itertools.permutations([both, "他和她在这里。"])} == {both}
