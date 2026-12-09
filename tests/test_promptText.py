from krillionhelper.answers.generator import cleanAnswer
from krillionhelper.config import DEFAULTS
from krillionhelper.screen.promptText import extractPrompt, isSamePrompt, normalizeOcrText, promptKey, selectPromptLines

STARTERS = DEFAULTS["promptStarters"]


def prompt(lines):
    return extractPrompt(normalizeOcrText(lines), STARTERS)


def test_extracts_prompt_and_drops_ui_noise():
    assert prompt(["ROUND 3", "Name a fruit", "0:12"]) == "Name a fruit"
    assert prompt(["Name a country", "in Africa!", "350 pts"]) == "Name a country in Africa!"
    assert prompt(["Narne a  type of cheese"]) == "Name a type of cheese"


def test_rejects_non_prompts():
    assert prompt(["Get ready..."]) is None
    assert prompt(["Score: 1200"]) is None
    assert prompt(["Name"]) is None
    assert prompt([]) is None


def test_fixes_obvious_ocr_noise():
    assert normalizeOcrText(["Name a fru1t  ,", "|"]) == "Name a frult, I"
    assert normalizeOcrText(["“Name”  a  c0lor"]) == '"Name" a color'
    assert normalizeOcrText(["Name a year 1990"]) == "Name a year 1990"


def test_same_prompt_tolerates_ocr_jitter():
    assert isSamePrompt("Name a fruit", "name a fruit.")
    assert isSamePrompt("Name a dog breed", "Name a dog bread")
    assert isSamePrompt("Name a fruit", "Name a fru")  # fading out


def test_different_prompts_are_new():
    assert not isSamePrompt("Name a fruit", "Name a vegetable")
    assert not isSamePrompt("Name a dog breed", "Name a cat breed")
    assert not isSamePrompt("Name a car", "Name a cat")
    assert not isSamePrompt("Name a fru", "Name a fruit")  # still being revealed
    assert not isSamePrompt(None, "Name a fruit")


def test_prompt_key():
    assert promptKey("Name a  Fruit!") == "name a fruit"


def test_clean_answer():
    assert cleanAnswer("1. Kiwano") == "Kiwano"
    assert cleanAnswer("- \"Rambutan\".") == "Rambutan"
    assert cleanAnswer("Here are 20 answers:") is None
    assert cleanAnswer("   ") is None


def test_prompt_block_from_whole_game_window():
    from krillionhelper.screen.ocr.line import OcrLine as L

    # Real Apple Vision output for the full Puffer Party window at 1x (your screenshot).
    lines = [
        L("515", 23.0, 36.0, 678.1),
        L('I" LEHL', 20.0, 38.0, 20.0),
        L("C A T E G OR ¥", 9.0, 120.8, 144.8),
        L("Name a body part spelled with three", 24.0, 148.8, 144.8),
        L("letters", 19.0, 181.8, 146.8),
        L("otter is UP_", 19.0, 655.2, 159.8),
        L("SEND", 12.0, 656.2, 611.2),
    ]
    want = "Name a body part spelled with three letters"
    assert extractPrompt(normalizeOcrText(selectPromptLines(lines, ["category"], STARTERS)), STARTERS, ["category"]) == want
    # Typing an answer into the game's box must not change the prompt.
    typed = lines[:5] + [L("ode", 19.0, 655.2, 159.8), L("SEND", 12.0, 656.2, 611.2)]
    assert extractPrompt(normalizeOcrText(selectPromptLines(typed, ["category"], STARTERS)), STARTERS, ["category"]) == want
    # "CATEGORY" seen while the card is empty: no prompt, not the chat box.
    empty = [lines[2], L("amoha is up...", 19.0, 655.2, 159.8), L("SEND", 12.0, 656.2, 611.2)]
    assert extractPrompt(normalizeOcrText(selectPromptLines(empty, ["category"], STARTERS)), STARTERS, ["category"]) is None


def test_button_level_with_prompt_stays_separate():
    from krillionhelper.screen.ocr.appleVision import groupIntoLines

    pieces = [
        (148.0, 24.0, 144.0, 420.0, "Name a disease that has a"),
        (150.0, 14.0, 1180.0, 40.0, "CHAT"),
        (181.0, 22.0, 145.0, 90.0, "vaccine"),
    ]
    assert [line.text for line in groupIntoLines(pieces)] == ["Name a disease that has a", "CHAT", "vaccine"]
    lines = groupIntoLines(pieces)
    assert selectPromptLines(lines, ["category"], STARTERS) == ["Name a disease that has a", "vaccine"]


def test_header_prompt_without_starter_word():
    assert extractPrompt("CATEGORY 3 Things that are yellow", STARTERS, ["category"], requireStarter=False) == "Things that are yellow"
    assert extractPrompt("CATEGORY 3 Your f", STARTERS, ["category"]) is None  # Puffer Party prompts start with "Name"
    assert extractPrompt("C A T E G O R Y 2", STARTERS, ["category"]) is None  # card header only


def test_constraints():
    from krillionhelper.answers.constraints import failedRules, parseConstraints

    three = parseConstraints("Name a body part spelled with three letters")
    assert not failedRules("Arm", three) and failedRules("Shin", three)
    b = parseConstraints("Name an animal that starts with the letter B")
    assert [label for label, _ in b] == ["starts with 'b'"]
    assert not failedRules("Bison", b) and failedRules("Cat", b)
    vowel = parseConstraints("Name a fruit that ends with a vowel")
    assert not failedRules("Banana", vowel) and failedRules("Kiwifruit", vowel)
    assert parseConstraints("Name a famous painter") == []
    assert [l for l, _ in parseConstraints("Name a country with at least 8 letters")] == ["letters >= 8"]


def test_clean_answer_rejects_model_commentary():
    for line in ["Rib - yes", "Shin - that's 4 letters, skip", "Tit? not appropriate", "Let me list three-letter body parts",
                 "Pit (armpit)", "Note: these are rare"]:
        assert cleanAnswer(line) is None, line
    assert cleanAnswer("Guinea-Bissau") == "Guinea-Bissau"
    assert cleanAnswer("DR Congo") == "DR Congo"


def test_ignores_chat_text_from_other_windows():
    # Seen live when the region showed a chat window instead of the game.
    assert prompt(["Give me a real example, bc this is e"]) is None
    assert prompt(["Say ougnt tat unis is no transaction across tools. digitalocean Free libraries do simple dedupe."]) is None
    assert prompt(["Name a body part spelled with three letters"]) == "Name a body part spelled with three letters"


def test_game_instructions_and_own_page_are_not_prompts():
    from krillionhelper.screen.ocr.line import OcrLine as L

    ignore = DEFAULTS["ignoreText"]
    assert selectPromptLines([L("Game. Name an answer and pass the puffer", 20, 100, 50)], ["category"], STARTERS, ignore) == []
    assert selectPromptLines([L("Name an answer and pass the puffer", 20, 100, 50)], ["category"], STARTERS, ignore) == []
    assert selectPromptLines([L("OCR missed it? Type the prompt", 14, 700, 900)], ["category"], STARTERS, ignore) == []
    assert selectPromptLines([L("Name a fruit", 24, 100, 50)], ["category"], STARTERS, ignore) == ["Name a fruit"]


def test_turn_lines_are_never_prompts():
    from krillionhelper.screen.ocr.line import OcrLine as L

    for junk in ["Your puffer. type an answer your puffer - type!", "E kiwi* Is up", "A kiwi is up", "kiwi is up..."]:
        lines = [L("CATEGORY 2", 9, 120, 145), L(junk, 24, 148, 145)]
        text = normalizeOcrText(selectPromptLines(lines, ["category"], STARTERS, DEFAULTS["ignoreText"]))
        assert extractPrompt(text, STARTERS, ["category"]) is None, junk


def test_frequency_rarity_orders_common_to_rare():
    from krillionhelper.answers.rarity import frequencyRarity

    values = [frequencyRarity(w) for w in ["Apple", "Grape", "Kumquat", "Acerola"]]
    assert values == sorted(values) and values[0] < 1 and values[-1] > 3
    assert frequencyRarity("Welsh poppy") > frequencyRarity("poppy")  # phrases are rarer than their words


def test_near_duplicates_merge():
    from krillionhelper.screen.promptText import isNearDuplicate

    assert isNearDuplicate("hotstenia", ["hofstenia"]) and isNearDuplicate("Nemertean", ["nemertean worm"])
    assert not isNearDuplicate("Cat", ["Bat"]) and not isNearDuplicate("Feijoa", ["Tamarillo"])


def test_unknown_words_get_no_rarity_signal():
    from krillionhelper.answers.rarity import frequencyRarity

    assert frequencyRarity("Hotstenia") is None  # never seen: maybe a typo, not "rarest"


def test_jinxed_prompt_keeps_its_small_qualifier_line():
    from krillionhelper.screen.ocr.line import OcrLine

    # Positions from a real Jinxed round (game window at 1x): header, big pixel-font prompt,
    # small qualifier, timer, answer box, hint and player names.
    lines = [
        OcrLine("ROUND 4 OF 5 · MATH & NUMBERS", 10, 132, 108),
        OcrLine("Name a geometry term", 26, 154, 106),
        OcrLine("(not a shape)", 11, 189, 107),
        OcrLine("27", 14, 218, 618),
        OcrLine("Your answer", 16, 262, 122),
        OcrLine("BREW", 12, 266, 580),
        OcrLine("Type an answer and hit Brew", 12, 316, 108),
        OcrLine("Sashvi", 9, 438, 128),
    ]
    selected = selectPromptLines(lines, DEFAULTS["promptHeaders"], STARTERS, DEFAULTS["ignoreText"])
    assert extractPrompt(normalizeOcrText(selected), STARTERS) == "Name a geometry term (not a shape)"


def test_small_text_that_is_not_a_qualifier_stays_out():
    from krillionhelper.screen.ocr.line import OcrLine

    lines = [OcrLine("Name a fruit", 26, 154, 106), OcrLine("Type an answer and hit Brew", 11, 189, 107)]
    assert selectPromptLines(lines, (), STARTERS) == ["Name a fruit"]


def test_pixel_font_name_lookalikes_still_count_as_name():
    from krillionhelper.screen.ocr.line import OcrLine

    # Jinxed, "Name a car brand" in a big pixel font: N read as M or H, "a" lost, wrapped line.
    for misread in ("Mame car", "Hame Car", "Nane car"):
        lines = [OcrLine("ROUND 2 OF 5 • GENERAL", 13, 158, 217), OcrLine(misread, 30, 180, 90), OcrLine("brand", 30, 218, 92),
                 OcrLine("Your answer", 16, 290, 100)]
        selected = selectPromptLines(lines, DEFAULTS["promptHeaders"], STARTERS, DEFAULTS["ignoreText"])
        assert extractPrompt(normalizeOcrText(selected), STARTERS).lower() == "name car brand"
    assert prompt(["Game. Name an answer and pass the puffer"]) != "Name. Name an answer and pass the puffer"


def test_stable_prompt_waits_for_two_agreeing_reads_and_prefers_the_fullest():
    from krillionhelper.screen.promptText import stablePrompt

    assert stablePrompt(["Name a part"]) is None
    assert stablePrompt(["Name a part", None, "Name a part of the face"]) is None
    # Jitter in small words and case doesn't break agreement; the fuller read wins.
    assert stablePrompt(["Name a part", "Name a part", "Name a a part of the face", "Name Part of the face"]) == "Name Part of the face"
    assert isSamePrompt("Name part of the face", "Name a a part of the face")
    assert isSamePrompt("Name a part of the face", "Name a part")  # a truncated read never replaces a fuller one
    assert not isSamePrompt("Name a part", "Name a part of the face")  # but a fuller read replaces a truncated one


def test_jinxed_toast_under_the_prompt_is_not_part_of_it():
    from krillionhelper.screen.ocr.line import OcrLine

    lines = [
        OcrLine("ROUND 3 OF 5 • COMICS & SUPERHEROES • CURSED", 13, 158, 217),
        OcrLine("Name superhero named", 30, 180, 90),
        OcrLine("after an animal", 30, 218, 92),
        OcrLine("You jinxed • Juanchito on Black Canary", 28, 256, 95),
        OcrLine("Say something...", 26, 292, 90),
    ]
    selected = selectPromptLines(lines, DEFAULTS["promptHeaders"], STARTERS, DEFAULTS["ignoreText"])
    assert extractPrompt(normalizeOcrText(selected), STARTERS) == "Name superhero named after an animal"


def test_quoted_past_prompts_on_the_summary_screen_are_ignored():
    from krillionhelper.screen.ocr.line import OcrLine

    lines = [OcrLine('"Name a country"', 20, 300, 100), OcrLine("Next game in 2s", 14, 340, 100)]
    assert selectPromptLines(lines, DEFAULTS["promptHeaders"], STARTERS, DEFAULTS["ignoreText"]) == []


def test_a_read_missing_a_line_of_a_wrapped_prompt_is_the_same_prompt():
    full = "Name a way to say thank you in another language (gracias...)"
    assert isSamePrompt(full, "Name you in another language (gracias...)")
    assert isSamePrompt(full, "Name way to you in another language (gracias...)")
    assert isSamePrompt(full, "Name say tha another")
    assert not isSamePrompt("Name you in another language (gracias...)", full)  # the fuller read wins
    assert not isSamePrompt(full, "Name a way to say goodbye")


def test_counts_read_as_letters_become_numbers():
    assert normalizeOcrText(["Name one of the ZO most populous countries in Europe (2023)"]) == (
        "Name one of the 20 most populous countries in Europe (2023)"
    )
    assert normalizeOcrText(["Name one of the top lO largest cities"]) == "Name one of the top 10 largest cities"
    assert normalizeOcrText(["Name the SO rich"]) == "Name the 50 rich"
    assert normalizeOcrText(["Name a US state"]) == "Name a US state"
    assert normalizeOcrText(["Name the BIG apple"]) == "Name the BIG apple"


def test_steady_prompt_switches_only_for_fuller_or_clearly_winning_reads():
    from types import SimpleNamespace

    from krillionhelper.app import TriviaApp
    from krillionhelper.screen.promptText import coreKey, isFullerRead

    current = "Name a country reached the semi-finals of the men's World Cup"
    fuller = "Name a country that has reached the semi-finals of the men's World Cup"
    noisy = "Name a country that the semi-finals of men's World Cup cursed"
    assert isFullerRead(current, fuller) and not isFullerRead(fuller, current)
    assert isFullerRead("Name a frui vegetable starts wil", "Name fruit or vegetable that starts with S")

    app = SimpleNamespace(lastOcrPrompt=current, state={"prompt": current})
    isNew = lambda prompt, recent, newRound=False: TriviaApp._isNewPrompt(app, prompt, newRound, recent)
    assert isNew(fuller, [coreKey(fuller)] * 2)  # a fuller read always wins
    mixed = [coreKey(current), coreKey(noisy)] * 5
    assert not isNew(noisy, mixed)  # two reads alternating: keep what is shown
    assert isNew(noisy, [coreKey(noisy)] * 8 + [coreKey(current)] * 2)  # the screen really changed
    assert isNew("Name a country", [], newRound=True)  # a new round's prompt, even if shorter


def test_a_hyphen_split_by_a_line_wrap_is_rejoined():
    from krillionhelper.answers.constraints import parseConstraints

    prompt = normalizeOcrText(["Name a three-", "letter currency code (USD...)"])
    assert prompt == "Name a three-letter currency code (USD...)"
    assert [rule for rule, _ in parseConstraints(prompt)] == ["letters == 3"]
    assert normalizeOcrText(["Name a word - Jinxed"]) == "Name a word - Jinxed"


def test_small_words_doubled_by_ocr_are_collapsed():
    from krillionhelper.answers.constraints import parseConstraints

    prompt = normalizeOcrText(['Name a word that starts with with "kn"'])
    assert prompt == 'Name a word that starts with "kn"'
    assert [rule for rule, _ in parseConstraints(prompt)] == ["starts with 'kn'"]
    assert normalizeOcrText(["Name a a part of the face"]) == "Name a part of the face"
    assert normalizeOcrText(["Name a Duran Duran song"]) == "Name a Duran Duran song"
    assert normalizeOcrText(["Name an island near Bora Bora"]) == "Name an island near Bora Bora"


def test_a_year_ending_the_prompt_is_kept_but_a_timer_is_not():
    lines = ["Name an actor who played a", "protagonist in a movie", "released in theaters in", "2026"]
    assert extractPrompt(normalizeOcrText(lines), STARTERS) == (
        "Name an actor who played a protagonist in a movie released in theaters in 2026"
    )
    assert extractPrompt("Name a fruit 23", STARTERS) == "Name a fruit"
    assert extractPrompt("Name a country in Europe 15s", STARTERS) == "Name a country in Europe"


def test_long_jinxed_prompts_are_kept():
    prompt = "Name a current or former member of a band or music group with 1M+ monthly listeners on Spotify"
    assert extractPrompt(prompt, STARTERS) == prompt


def test_symbols_are_not_words():
    assert extractPrompt("Name & details", STARTERS) is None
    assert extractPrompt("Name a fruit", STARTERS) == "Name a fruit"


def test_front_app_is_the_frontmost_normal_window_at_the_point():
    from krillionhelper.screen.frontWindow import frontAppAt

    def window(app, x, y, w, h, layer=0):
        return {"kCGWindowOwnerName": app, "kCGWindowLayer": layer,
                "kCGWindowBounds": {"X": x, "Y": y, "Width": w, "Height": h}}

    windows = [  # front to back
        window("Window Server", 0, 0, 1512, 33, layer=25),
        window("Messages", 0, 100, 500, 500),
        window("Google Chrome", 0, 34, 1512, 886),
    ]
    assert frontAppAt(250, 300, windows) == "Messages"
    assert frontAppAt(900, 300, windows) == "Google Chrome"
    assert frontAppAt(900, 10, windows) is None  # only the menu bar there
