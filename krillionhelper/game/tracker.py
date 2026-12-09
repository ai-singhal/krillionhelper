"""Watch the whole game window and record what happens: rounds, whose turn it is,
the guesses other players make, and how many players are left.

Everything goes into SQLite (game.sqlite3) so it can be used later:
- guesses seen this round are removed from the answer list,
- guesses seen for the same prompt in earlier games are sent to Claude as "too common".

Guess detection is a heuristic built from what the game shows: a guess is short text that
newly appears during a round, away from the answer box, the prompt card and the HUD.
Raw OCR snapshots are stored too (table observations) so the parser can be improved later.
"""

import json
import re
import sqlite3
import threading
import time
from difflib import SequenceMatcher

from .colors import DEFAULT_TIER_COLORS, tierForColor
from ..screen.promptText import promptKey

IS_UP = re.compile(r"([A-Za-z0-9_.]{2,24})\s+is\s+up\b", re.IGNORECASE)
YOUR_TURN = re.compile(r"your\s*puffer|type\s*an?\s*answer", re.IGNORECASE)  # the answer box when it's your turn
YOU = "you"
# The game's verdict on your answer, e.g. '"turnstile": no echo. keep going'.
VERDICT = re.compile(r'^\W*["“”\'](?P<answer>[^"“”\',\[\]]{1,40})["“”\']\s*[:;.,\-]\s*(?P<message>[A-Za-z][A-Za-z .,:;!\-]{1,60})$')
RESULT = re.compile(r"\bYOU\s+(WIN|WON|LOSE|LOST)\b", re.IGNORECASE)
RATING = re.compile(r"\bRATING\s*(\d{3,4})\s*([+\-−]\s?\d{1,3})?", re.IGNORECASE)
# Puffer Party's verdict lines are only shown for answers that did NOT go through:
#   "no echo. keep going" = the game didn't recognize it (you still hold the puffer)
#   "already said"         = someone used it already this round
# An accepted answer shows a rarity tier badge instead (PLANKTON, SCHOOLER, RARE, ...).
ACCEPTED_MESSAGE = re.compile(r"(?!x)x")  # no verdict line means accepted
REJECTED_MESSAGE = re.compile(r"echo|already|taken|used|repeat|invalid|not\s+(a|an|valid|accepted|in)|unknown|try\s+again|nope|wrong|keep", re.IGNORECASE)
TIER = re.compile(r"\b(PLANKTON|TOO\s*CLEVER|SCHOOLER|RARE|DEEP\s*CUT|ONE\s+IN\s+A\s+KRILLION)\b")
TIER_POINTS = {"PLANKTON": 10, "TOOCLEVER": 15, "SCHOOLER": 30, "RARE": 60, "DEEPCUT": 85, "ONEINAKRILLION": 100}
# OCR often garbles the turn line ("madz is UD", "ma dz 1s. Up"); never treat those as guesses.
IS_UP_FUZZY = re.compile(r"[il1|][s5]\.?\s*u\s*[pdo]\b|\bup\.{2,}|\.\.\.$", re.IGNORECASE)
FLOATING = re.compile(r"f\s?l\s?o\s?a\s?t\s?i\s?n\s?g\D{0,4}(\d{1,2})\s*/\s*(\d{1,2})", re.IGNORECASE)
UI_TEXT = re.compile(
    r"^(send|chat|players?|floating|unrated|rated|category|round|skip|pass|ready|waiting|lobby|start|leave|exit|settings|menu|"
    r"you|your turn|your puffer|time'?s up|timeout|eliminated|winner|wins?|out|ok|go|from screen)\b",
    re.IGNORECASE,
)
MAX_GUESS_WORDS = 4
MAX_GUESS_CHARS = 32
BURST_LIMIT = 4  # more new lines than this at once is a screen change, not a guess
BASELINE_OBSERVATIONS = 2  # text already on screen in the first frames of a round is UI, not guesses


def samePlayer(a, b):
    """OCR reads one name several ways ("madz", "madza", "madam")."""
    if not a or not b:
        return False
    if a == YOU or b == YOU:
        return a == b
    return SequenceMatcher(None, normalizeGuess(a), normalizeGuess(b)).ratio() >= 0.6


def normalizeGuess(text):
    """Lowercase letters/digits only, with a plain trailing plural "s" dropped, for matching."""
    key = re.sub(r"[^a-z0-9]+", "", text.lower())
    if len(key) > 3 and key.endswith("s") and not key.endswith("ss"):
        key = key[:-1]
    return key


class GameTracker:
    def __init__(self, path, ignoreBottom=0.22, playerName=None):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS rounds (
                id INTEGER PRIMARY KEY, prompt TEXT NOT NULL, promptKey TEXT NOT NULL,
                startedAt REAL NOT NULL, playersLeft INTEGER, playersTotal INTEGER);
            CREATE TABLE IF NOT EXISTS guesses (
                id INTEGER PRIMARY KEY, roundId INTEGER NOT NULL, promptKey TEXT NOT NULL,
                player TEXT, text TEXT NOT NULL, normalized TEXT NOT NULL, seenAt REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS myAnswers (
                id INTEGER PRIMARY KEY, roundId INTEGER, promptKey TEXT, text TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS observations (
                id INTEGER PRIMARY KEY, roundId INTEGER, at REAL NOT NULL, lines TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY, prompt TEXT NOT NULL, promptKey TEXT NOT NULL, answer TEXT NOT NULL,
                normalized TEXT NOT NULL, verdict TEXT NOT NULL, source TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS attempts (
                id INTEGER PRIMARY KEY, roundId INTEGER, prompt TEXT, promptKey TEXT, player TEXT,
                text TEXT NOT NULL, normalized TEXT NOT NULL, outcome TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS insights (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, text TEXT NOT NULL, basedOn INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS verdicts (
                id INTEGER PRIMARY KEY, roundId INTEGER, prompt TEXT, answer TEXT NOT NULL,
                message TEXT NOT NULL, label TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS candidates (
                id INTEGER PRIMARY KEY, roundId INTEGER, prompt TEXT NOT NULL, answer TEXT NOT NULL,
                normalized TEXT NOT NULL, finalRank INTEGER, source TEXT, modelPosition REAL,
                pValid REAL, rarity REAL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS games (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, roundId INTEGER, result TEXT,
                rating INTEGER, delta INTEGER);
            CREATE TABLE IF NOT EXISTS acceptances (
                id INTEGER PRIMARY KEY, roundId INTEGER, prompt TEXT, player TEXT, answer TEXT NOT NULL,
                normalized TEXT NOT NULL, tier TEXT, points INTEGER, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS tierColors (
                tier TEXT PRIMARY KEY, r REAL NOT NULL, g REAL NOT NULL, b REAL NOT NULL, samples INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS guessesByPrompt ON guesses (promptKey);
            CREATE INDEX IF NOT EXISTS feedbackByPrompt ON feedback (promptKey);
            """
        )
        try:  # added after the first release; older databases get the column here
            self.db.execute("ALTER TABLE candidates ADD COLUMN freqRarity REAL")
        except sqlite3.OperationalError:
            pass
        self.db.commit()
        self.ignoreBottom = ignoreBottom
        self.playerName = playerName
        self.tierColors = dict(DEFAULT_TIER_COLORS)
        for tier, r, g, b in self.db.execute("SELECT tier, r, g, b FROM tierColors"):
            self.tierColors[tier] = (r, g, b)
        self.roundId = None
        self.promptKey = None
        self.prompt = None
        # Player names show up all over the screen (and garbled by OCR); never count them as guesses.
        self.knownPlayers = {p.lower() for (p,) in self.db.execute("SELECT DISTINCT player FROM guesses WHERE player IS NOT NULL AND player != 'you'")}
        if playerName:
            self.knownPlayers.add(playerName.lower())
        self.currentUp = None
        self._resetRoundMemory()

    def _resetRoundMemory(self):
        # Verdict lines from the last round can still be on screen when the next prompt appears.
        self.staleVerdicts = getattr(self, "verdictsSeen", set()) | getattr(self, "staleVerdicts", set())
        self.baseline = set()
        self.observationCount = 0
        self.previousTexts = set()
        self.guessedKeys = set()
        self.turnTyped = []  # what the active player has typed so far this turn, oldest first
        self.typedColor = {}  # latest ink color of each typed text this turn
        self.typedFirstColor = {}  # its color when first seen (while still being typed)
        self.turnAbandoned = []  # full words typed and then replaced this turn (likely rejected)
        self.myTurnCopies = []  # answers copied from the page during your current turn
        self.verdictsSeen = set()
        self.badgeVisible = False
        self.turnTier = None  # tier badge that appeared during the current turn = its answer was accepted
        self.lastLinesJson = None

    # ---------- writes ----------

    def startRound(self, prompt):
        with self.lock:
            key = promptKey(prompt)
            if key == self.promptKey:
                return self.roundId
            cursor = self.db.execute(
                "INSERT INTO rounds (prompt, promptKey, startedAt) VALUES (?, ?, ?)", (prompt, key, time.time())
            )
            self.db.commit()
            self.roundId, self.promptKey, self.prompt = cursor.lastrowid, key, prompt
            self._resetRoundMemory()
            return self.roundId

    def recordMyAnswer(self, text):
        with self.lock:
            if self.currentUp == YOU:
                self.myTurnCopies.append(text)
            self.db.execute(
                "INSERT INTO myAnswers (roundId, promptKey, text, at) VALUES (?, ?, ?, ?)",
                (self.roundId, self.promptKey, text, time.time()),
            )
            self.db.commit()

    def observe(self, lines, frameHeight, promptTexts=(), ownAnswers=()):
        """Feed one OCR read of the game window. Returns newly seen guesses [{text, player}].

        ownAnswers: what this app's page is showing; if the page sits inside the game area,
        its list must not be mistaken for other players' guesses."""
        now = time.time()
        own = {normalizeGuess(a) for a in ownAnswers}
        ownAnswers = list(ownAnswers)
        pageLines = [line for line in lines if normalizeGuess(re.sub(r"^\d{1,2}\s+", "", line.text)) in own]
        if len(pageLines) >= 4:  # many of our answers at once: this app's page is inside the game area
            lines = [line for line in lines if line not in pageLines]
        promptWords = {w for t in promptTexts for w in re.findall(r"[a-z]+", t.lower())}
        with self.lock:
            linesJson = json.dumps([[line.text, line.height, line.top, line.left, line.width, line.color] for line in lines])
            if linesJson != self.lastLinesJson:
                self.lastLinesJson = linesJson
                self.db.execute(
                    "INSERT INTO observations (roundId, at, lines) VALUES (?, ?, ?)", (self.roundId, now, linesJson)
                )

            for line in lines:
                floating = FLOATING.search(line.text)
                if floating and self.roundId:
                    self.db.execute(
                        "UPDATE rounds SET playersLeft = ?, playersTotal = ? WHERE id = ?",
                        (int(floating.group(1)), int(floating.group(2)), self.roundId),
                    )

            found, labels = [], []
            for line in lines:
                self._readVerdict(line.text, now, found, labels)
            self._readResult(lines, now)
            self._readTier(lines)
            if self.roundId is not None:
                self._crossOutTyped(lines, frameHeight, ownAnswers, now, found)

            allTexts = {cleanGuessText(line.text).lower() for line in lines}
            colors = {cleanGuessText(line.text).lower(): line.color for line in lines if line.color}
            texts = {}
            for line in lines:
                text = cleanGuessText(line.text)
                # On your turn your typing is in the answer box at the bottom; otherwise ignore that area.
                bottom = 0 if self.currentUp == YOU else self.ignoreBottom
                if not text or not looksLikeGuess(text, line, frameHeight, bottom):
                    continue
                if self._isPlayerName(text) or set(re.findall(r"[a-z]+", text.lower())) <= promptWords:
                    continue
                texts[text.lower()] = text

            self.observationCount += 1
            if self.roundId is None or self.observationCount <= BASELINE_OBSERVATIONS:
                self.baseline |= allTexts
                self.db.commit()
                return {"guesses": [g for g in found if g], "labels": labels}

            # Puffer Party shows the active player's answer live as they type ("pil", "pillo", "pillow").
            # Their guess is whatever they had typed when the turn moved to someone else.
            upNow = self._whoIsUp(lines)
            if upNow and not samePlayer(upNow, self.currentUp):
                if self.currentUp:
                    self._finishTurn(self.currentUp, now, found, labels, ownAnswers)
                self.turnTyped, self.turnAbandoned, self.myTurnCopies = [], [], []
                self.typedColor, self.typedFirstColor = {}, {}
                self.currentUp = upNow
            ownKeys = {normalizeGuess(a) for a in ownAnswers}
            fresh = [
                text for text in texts.values()
                if text.lower() not in self.baseline and len(re.sub(r"[^A-Za-z]", "", text)) >= 2
                and text.lower() not in self.previousTexts and normalizeGuess(text) not in ownKeys
            ]
            self.previousTexts = set(texts)
            if len(fresh) > 2:  # several new lines at once: a screen change or this app's page, not typing
                fresh = []
            for text in fresh:
                if colors.get(text.lower()):
                    self.typedColor[text.lower()] = colors[text.lower()]
                    self.typedFirstColor.setdefault(text.lower(), colors[text.lower()])
                if not self.turnTyped or self.turnTyped[-1].lower() != text.lower():
                    previous = self.turnTyped[-1] if self.turnTyped else None
                    if (previous and len(normalizeGuess(previous)) >= 4 and not isContinuation(previous, text)
                            and len(self.turnAbandoned) < 5):
                        self.turnAbandoned.append(previous)
                    self.turnTyped = (self.turnTyped + [text])[-30:]
            self.db.commit()
            return {"guesses": [g for g in found if g], "labels": labels}

    def _readTier(self, lines):
        """A tier badge appearing = the answer just played was accepted. When the tier name is
        written out, its on-screen color is learned, so the color alone can identify it later."""
        tier = None
        for line in lines:
            match = TIER.search(line.text)
            if match:
                tier = re.sub(r"\s+", " ", match.group(1).upper())
                if line.color:
                    self._learnTierColor(tier, line.color)
        if tier and not self.badgeVisible:
            self.turnTier = tier
        self.badgeVisible = bool(tier)

    def _tierFromColorChange(self, key):
        """The answer changed color during the turn (typed, then shown in its tier's color)."""
        first, last = self.typedFirstColor.get(key), self.typedColor.get(key)
        if not first or not last or sum((a - b) ** 2 for a, b in zip(first, last)) ** 0.5 < 60:
            return None
        learned = {t for (t,) in self.db.execute("SELECT tier FROM tierColors")}
        # Grey is too close to ordinary UI text to trust before the game has shown it in text.
        colors = {t: c for t, c in self.tierColors.items() if t != "PLANKTON" or t in learned}
        return tierForColor(last, colors)

    def _learnTierColor(self, tier, rgb):
        row = self.db.execute("SELECT r, g, b, samples FROM tierColors WHERE tier = ?", (tier,)).fetchone()
        n = row[3] if row else 0
        old = row[:3] if row else rgb
        new = tuple((o * n + c) / (n + 1) for o, c in zip(old, rgb))
        self.db.execute("INSERT OR REPLACE INTO tierColors (tier, r, g, b, samples) VALUES (?, ?, ?, ?, ?)", (tier, *new, n + 1))
        self.tierColors[tier] = new

    def _crossOutTyped(self, lines, frameHeight, ownAnswers, now, found):
        """Someone (you in the answer box, or an opponent) has fully typed one of our answers:
        it's being played, so cross it out right away instead of waiting for the turn to end."""
        for line in lines:
            typed = cleanGuessText(line.text)
            if not typed or not re.search(r"[A-Za-z]{2}", typed) or len(typed) > MAX_GUESS_CHARS:
                continue
            match = matchAnswer(typed, ownAnswers)
            if not match:
                continue
            inAnswerBox = line.top is not None and frameHeight and line.top > frameHeight * (1 - self.ignoreBottom)
            player = YOU if inAnswerBox else (self.currentUp or "someone")
            if not self._isPlayerName(typed):
                found.append(self._recordGuess(match, player, now))

    def _readResult(self, lines, now):
        """End-of-game screen: "YOU WIN ... RATING 1247 +16". One row per game."""
        text = " | ".join(line.text for line in lines)
        result, rating = RESULT.search(text), RATING.search(text)
        if not result or not rating:
            return
        value = int(rating.group(1))
        delta = int(re.sub(r"[^\d\-+]", "", rating.group(2).replace("−", "-"))) if rating.group(2) else None
        last = self.db.execute("SELECT at, rating, delta FROM games ORDER BY id DESC LIMIT 1").fetchone()
        if last and now - last[0] < 90 and last[1] == value:
            return  # the same results screen, read again
        outcome = "win" if result.group(1).upper() in ("WIN", "WON") else "loss"
        self.db.execute(
            "INSERT INTO games (at, roundId, result, rating, delta) VALUES (?, ?, ?, ?, ?)",
            (now, self.roundId, outcome, value, delta),
        )

    def _readVerdict(self, text, now, found, labels):
        """'"turnstile": no echo. keep going' = the game's verdict on an answer you played."""
        match = VERDICT.match(text.strip())
        if not match or self.roundId is None:
            return
        answer = cleanGuessText(match.group("answer"))
        message = match.group("message").strip()
        key = normalizeGuess(answer)
        if not key or key in self.verdictsSeen or key in self.staleVerdicts:
            return
        if self.observationCount < BASELINE_OBSERVATIONS:
            self.staleVerdicts.add(key)  # already on screen when the round started: last round's
            return
        self.verdictsSeen.add(key)
        if ACCEPTED_MESSAGE.search(message):
            label = "accepted"
        elif REJECTED_MESSAGE.search(message):
            label = "rejected"
        else:
            label = "unknown"
        self.db.execute(
            "INSERT INTO verdicts (roundId, prompt, answer, message, label, at) VALUES (?, ?, ?, ?, ?, ?)",
            (self.roundId, self.prompt, answer, message, label, now),
        )
        found.append(self._recordGuess(answer, YOU, now))  # played, so it's gone either way
        if label != "unknown":
            self._insertFeedback(self.prompt, answer, label, "game")
            labels.append((answer, label))

    def _finishTurn(self, player, now, found, labels, ownAnswers=()):
        """The turn moved on: hide what the player played. If a tier badge appeared during the
        turn, the game accepted that answer (and the badge says how rare it was)."""
        rawTyped = self._finalTyped()
        typed = self._complete(rawTyped, ownAnswers)
        tier, self.turnTier = self.turnTier, None
        if not tier and rawTyped:  # no tier text: read it from the color the answer turned
            tier = self._tierFromColorChange(rawTyped.lower())
        if player == YOU:
            final = self.myTurnCopies[-1] if self.myTurnCopies else typed
            if final:
                found.append(self._recordGuess(final, YOU, now))
                if tier:
                    self._insertFeedback(self.prompt, final, "accepted", "game")
                    self._insertAcceptance(YOU, final, tier, now)
                    labels.append((final, "accepted"))
            return
        if typed:
            found.append(self._recordGuess(typed, player, now))
            self._insertAttempt(player, typed, f"accepted ({tier})" if tier else "final", now)
            if tier:
                self._insertAcceptance(player, typed, tier, now)
        for text in self.turnAbandoned:
            if not typed or normalizeGuess(text) != normalizeGuess(typed):
                self._insertAttempt(player, self._complete(text, ownAnswers), "abandoned", now)

    def _insertAcceptance(self, player, answer, tier, now):
        if self.db.execute(
            "SELECT 1 FROM acceptances WHERE roundId = ? AND normalized = ?", (self.roundId, normalizeGuess(answer))
        ).fetchone():
            return  # one answer, one acceptance (the badge can be read more than once)
        self.db.execute(
            "INSERT INTO acceptances (roundId, prompt, player, answer, normalized, tier, points, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (self.roundId, self.prompt, player, answer, normalizeGuess(answer), tier,
             TIER_POINTS.get(re.sub(r"\s+", "", tier.upper())), now),
        )

    def _complete(self, text, ownAnswers):
        """OCR often catches a word before the last keystrokes ("appl"); use the full answer when
        exactly one of our answers starts with it."""
        if not text:
            return text
        key = normalizeGuess(text)
        matches = {a for a in ownAnswers if normalizeGuess(a).startswith(key) and normalizeGuess(a) != key}
        return matches.pop() if len(matches) == 1 and len(key) >= 3 else text

    def _insertAttempt(self, player, text, outcome, now):
        self.db.execute(
            "INSERT INTO attempts (roundId, prompt, promptKey, player, text, normalized, outcome, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (self.roundId, self.prompt, self.promptKey, player, text, normalizeGuess(text), outcome, now),
        )

    def _whoIsUp(self, lines):
        for line in lines:
            if YOUR_TURN.search(line.text):
                return YOU
            up = IS_UP.search(line.text)
            if up:
                if self.playerName and samePlayer(up.group(1), self.playerName):
                    return YOU
                self.knownPlayers.add(up.group(1).lower())
                return up.group(1)
        return None

    def _finalTyped(self):
        """The last thing typed this turn that looks like a word (partial typing is ignored)."""
        for text in reversed(self.turnTyped):
            if len(normalizeGuess(text)) >= 3 and not self._isPlayerName(text):
                return text
        return None

    def _recordGuess(self, text, player, now):
        key = normalizeGuess(text)
        if not key or key in self.guessedKeys:
            return None
        self.guessedKeys.add(key)
        self.db.execute(
            "INSERT INTO guesses (roundId, promptKey, player, text, normalized, seenAt) VALUES (?, ?, ?, ?, ?, ?)",
            (self.roundId, self.promptKey, player, text, key, now),
        )
        return {"text": text, "player": player}

    def recordFeedback(self, prompt, answer, verdict, source="me"):
        """verdict: "accepted" or "rejected" by the game's checker. source "me" (your ✓/✗) beats "auto"."""
        with self.lock:
            self._insertFeedback(prompt, answer, verdict, source)
            self.db.commit()

    def _insertFeedback(self, prompt, answer, verdict, source):
        if not prompt or not answer:
            return
        self.db.execute(
            "INSERT INTO feedback (prompt, promptKey, answer, normalized, verdict, source, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (prompt, promptKey(prompt), answer, normalizeGuess(answer), verdict, source, time.time()),
        )

    def _isPlayerName(self, text):
        key = normalizeGuess(text)
        return any(SequenceMatcher(None, key, normalizeGuess(p)).ratio() >= 0.7 for p in self.knownPlayers)

    # ---------- reads ----------

    def feedbackFor(self, prompt):
        """Latest verdict per answer for this prompt: {"accepted": [...], "rejected": [...]} (normalized)."""
        with self.lock:
            # Your own ✓/✗ (source "me") outranks the automatic guess, whatever came later.
            rows = self.db.execute(
                "SELECT normalized, verdict FROM feedback WHERE promptKey = ? ORDER BY CASE source WHEN 'me' THEN 2 WHEN 'game' THEN 1 ELSE 0 END, at", (promptKey(prompt),)
            ).fetchall()
        latest = dict(rows)
        return {v: sorted(k for k, verdict in latest.items() if verdict == v) for v in ("accepted", "rejected")}

    def lessons(self, limit=12):
        """Recent checker verdicts across all prompts, newest first: {"rejected": [(prompt, answer)], "accepted": [...]}"""
        with self.lock:
            out = {}
            for verdict in ("rejected", "accepted"):
                out[verdict] = self.db.execute(
                    "SELECT prompt, answer FROM feedback WHERE verdict = ? ORDER BY at DESC LIMIT ?", (verdict, limit)
                ).fetchall()
        return out

    def myAnswersThisRound(self):
        with self.lock:
            rows = self.db.execute("SELECT text FROM myAnswers WHERE roundId = ?", (self.roundId,)).fetchall()
        return {normalizeGuess(text): text for (text,) in rows}

    def guessCounts(self, prompt):
        """How often each answer was guessed for this prompt in earlier rounds: {normalized: count}."""
        with self.lock:
            rows = self.db.execute(
                "SELECT normalized, COUNT(*) FROM guesses WHERE promptKey = ? AND roundId != ? GROUP BY normalized",
                (promptKey(prompt), self.roundId or -1),
            ).fetchall()
        return dict(rows)

    def otherPlayersRecent(self, limit=15):
        """Recent guesses other players made on other prompts: (prompt, guess). Mostly accepted answers."""
        with self.lock:
            return self.db.execute(
                "SELECT r.prompt, g.text FROM guesses g JOIN rounds r ON r.id = g.roundId "
                "WHERE g.promptKey != ? ORDER BY g.seenAt DESC LIMIT ?",
                (self.promptKey or "", limit),
            ).fetchall()

    def commonGuesses(self, prompt, limit=25):
        """Guesses other players gave for this prompt in earlier rounds, most frequent first."""
        with self.lock:
            rows = self.db.execute(
                "SELECT MIN(text), COUNT(*) AS n FROM guesses WHERE promptKey = ? AND roundId != ? "
                "GROUP BY normalized ORDER BY n DESC LIMIT ?",
                (promptKey(prompt), self.roundId or -1, limit),
            ).fetchall()
        return [text for text, _ in rows]

    def goldAnswers(self, prompt):
        """Answers the checker accepted from you for this prompt that no other player has used: rare and proven."""
        key = promptKey(prompt)
        with self.lock:
            rows = self.db.execute(
                "SELECT answer, normalized, verdict FROM feedback WHERE promptKey = ? ORDER BY CASE source WHEN 'me' THEN 2 WHEN 'game' THEN 1 ELSE 0 END, at", (key,)
            ).fetchall()
            others = {n for (n,) in self.db.execute("SELECT normalized FROM guesses WHERE promptKey = ? AND player != ?", (key, YOU))}
        latest = {}
        for answer, normalized, verdict in rows:
            latest[normalized] = (answer, verdict)
        return [answer for normalized, (answer, verdict) in latest.items() if verdict == "accepted" and normalized not in others]

    def labelCount(self):
        """Real verdicts only: your answers' outcomes and accepted answers with tiers."""
        with self.lock:
            feedback = self.db.execute("SELECT COUNT(*) FROM feedback").fetchone()[0]
            accepted = self.db.execute("SELECT COUNT(*) FROM acceptances").fetchone()[0]
        return feedback + accepted

    def distillExamples(self):
        """Everything the rules writer learns from: verdicts on your answers and other players' attempts."""
        with self.lock:
            verdicts = self.db.execute(
                "SELECT prompt, answer, verdict, source FROM feedback ORDER BY at DESC LIMIT 200"
            ).fetchall()
            attempts = self.db.execute(
                "SELECT prompt, text, outcome FROM attempts WHERE prompt IS NOT NULL ORDER BY at DESC LIMIT 150"
            ).fetchall()
            attempts += [
                (p, a, f"game said: {m}")
                for p, a, m in self.db.execute("SELECT prompt, answer, message FROM verdicts ORDER BY at DESC LIMIT 100")
            ]
        return verdicts, attempts

    def recordCandidates(self, prompt, rows):
        """Every answer we offered this round, with its scores and final rank (rows: dicts)."""
        with self.lock:
            now = time.time()
            self.db.executemany(
                "INSERT INTO candidates (roundId, prompt, answer, normalized, finalRank, source, modelPosition, pValid, rarity, freqRarity, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (self.roundId, prompt, r["answer"], normalizeGuess(r["answer"]), r["rank"], r.get("source"),
                     r.get("position"), r.get("pValid"), r.get("rarity"), r.get("freqRarity"), now)
                    for r in rows
                ],
            )
            self.db.commit()

    def repeatRateByRarity(self, minSamples=8):
        """Learned from the game's verdicts: how often an answer of each rarity band (Jev 0-4)
        came back "already said". {band: rate}, only for bands with enough evidence."""
        with self.lock:
            rows = self.db.execute("SELECT answer, message, roundId FROM verdicts").fetchall()
            bands = {}
            for answer, message, roundId in rows:
                row = self.db.execute(
                    "SELECT rarity FROM candidates WHERE roundId = ? AND normalized = ? AND rarity IS NOT NULL ORDER BY id DESC LIMIT 1",
                    (roundId, normalizeGuess(answer)),
                ).fetchone()
                if not row:
                    continue
                band = min(int(row[0]), 3)
                total, repeats = bands.get(band, (0, 0))
                lowered = message.lower()
                repeated = "already" in lowered or ("echo" in lowered and "no echo" not in lowered)
                bands[band] = (total + 1, repeats + int(repeated))
        return {band: repeats / total for band, (total, repeats) in bands.items() if total >= minSamples}

    def pointsByRarityBand(self, minSamples=6):
        """Learned from results: average points an answer of each rarity band (0-3) actually earned.
        Accepted answers score their tier's points; "no echo" and "already said" score 0."""
        with self.lock:
            outcomes = [(a, r, p) for a, r, p in self.db.execute(
                "SELECT answer, roundId, points FROM acceptances WHERE points IS NOT NULL")]
            outcomes += [(a, r, 0) for a, r in self.db.execute("SELECT answer, roundId FROM verdicts")]
            bands = {}
            for answer, roundId, points in outcomes:
                row = self.db.execute(
                    "SELECT rarity, freqRarity FROM candidates WHERE roundId = ? AND normalized = ? ORDER BY id DESC LIMIT 1",
                    (roundId, normalizeGuess(answer)),
                ).fetchone()
                if not row or row[0] is None:
                    continue
                rarity = row[0] if row[1] is None else (row[0] + row[1]) / 2
                bands.setdefault(min(int(rarity), 3), []).append(points)
        return {band: sum(p) / len(p) for band, p in bands.items() if len(p) >= minSamples}

    def gameStats(self):
        with self.lock:
            rows = self.db.execute("SELECT result, rating, delta FROM games ORDER BY id").fetchall()
        wins = sum(r[0] == "win" for r in rows)
        return {"games": len(rows), "wins": wins, "rating": rows[-1][1] if rows else None,
                "lastDelta": rows[-1][2] if rows else None}

    def saveInsights(self, text, basedOn):
        with self.lock:
            self.db.execute("INSERT INTO insights (at, text, basedOn) VALUES (?, ?, ?)", (time.time(), text, basedOn))
            self.db.commit()

    def latestInsights(self):
        with self.lock:
            row = self.db.execute("SELECT text, basedOn FROM insights ORDER BY id DESC LIMIT 1").fetchone()
        return row or (None, 0)

    def stats(self):
        with self.lock:
            rounds = self.db.execute("SELECT COUNT(*) FROM rounds").fetchone()[0]
            guesses = self.db.execute("SELECT COUNT(*) FROM guesses WHERE player != ?", (YOU,)).fetchone()[0]
            mine = self.db.execute("SELECT COUNT(*) FROM myAnswers").fetchone()[0]
            latest = {}
            for key, normalized, verdict in self.db.execute(
                "SELECT promptKey, normalized, verdict FROM feedback ORDER BY CASE source WHEN 'me' THEN 2 WHEN 'game' THEN 1 ELSE 0 END, at"
            ):
                latest[(key, normalized)] = verdict
            attempts = self.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
            attempts += self.db.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0]
        accepted = sum(v == "accepted" for v in latest.values())
        rejected = sum(v == "rejected" for v in latest.values())
        return {
            "rounds": rounds, "guesses": guesses, "myAnswers": mine, "accepted": accepted, "rejected": rejected,
            "acceptRate": round(100 * accepted / (accepted + rejected)) if accepted + rejected else None,
            "attempts": attempts, **self.gameStats(),
        }


def matchAnswer(typed, answers):
    """The answer in `answers` that `typed` spells out (exactly, near-spelled, or nearly complete)."""
    key = normalizeGuess(typed)
    if len(key) < 3:
        return None
    for answer in answers:
        other = normalizeGuess(answer)
        if key == other:
            return answer
        if len(key) >= 5 and other.startswith(key) and len(key) >= 0.85 * len(other):
            return answer
        if len(key) >= 5 and abs(len(key) - len(other)) <= 2 and SequenceMatcher(None, key, other).ratio() >= 0.88:
            return answer
    return None


def isContinuation(previous, current):
    """Is `current` the same answer still being typed or corrected ("pil" -> "pillow", "pillw" -> "pillow")?"""
    a, b = normalizeGuess(previous), normalizeGuess(current)
    return b.startswith(a[: max(1, len(a) - 2)]) or a.startswith(b)


def cleanGuessText(text):
    text = re.sub(r"^\W{0,2}\d{1,2}\s+(?=[A-Za-z])", "", text.strip())  # your hearts count before the answer box ("·2 turnstile")
    text = text.strip().strip("\"'`“”‘’").rstrip("!.?…,|").strip()  # "|" is the typing cursor
    text = re.sub(r"^[^A-Za-z0-9]+", "", text)
    return text


def looksLikeGuess(text, line, frameHeight, ignoreBottom):
    if not re.search(r"[A-Za-z]{2}", text):
        return False
    if len(text) > MAX_GUESS_CHARS or len(text.split()) > MAX_GUESS_WORDS:
        return False
    if IS_UP.search(text) or IS_UP_FUZZY.search(text) or FLOATING.search(text) or UI_TEXT.match(text) or TIER.search(text.upper()):
        return False
    if re.match(r"^\d{1,2}\s+\S", text):
        return False  # a numbered list line (this app's own page)
    if re.search(r"[\[\]{}<>=]|', '|\bgone:", text):
        return False  # code or log text from another window
    if len(re.findall(r"(?<=\d)(?=[A-Za-z])|(?<=[A-Za-z])(?=\d)", text)) > 1:
        return False  # letters and digits jumbled together ("1U50") is OCR noise
    if sum(ch.isdigit() for ch in text) >= 0.4 * len(text.replace(" ", "")):
        return False  # mostly digits: scores, timers, HUD ("VW 1231")
    if re.fullmatch(r"[\d\s/:\-x#]+", text):
        return False
    if line.top is not None and frameHeight and line.top > frameHeight * (1 - ignoreBottom):
        return False  # the answer box (your own typing) and buttons
    return True
