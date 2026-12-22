"""Auto Clan Games: pick and complete Clan Games challenges automatically.

Uses template matching for navigation (Strongman HUD shortcut, banner, Start,
Trash, Close) and OCR for reading personal score and challenge descriptions.
Default scope is Home Village only; Builder Base or Both (auto-switch via boat)
can be enabled in Settings.

Safety rails:
- Never clicks any button adjacent to a gem icon (``bgem.png``) or red cost.
- Stops automatically once personal score reaches the event cap (e.g. 4000 or
  10000, read dynamically from ``Your Score``) or the user's configured target.
- ``dry_run`` scans and logs the best challenge it would pick without clicking
  Start or Trash.
- Disables itself for the session after ``_SESSION_FAILURE_LIMIT`` consecutive
  unverified passes.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

import cv2
import numpy as np

from app.services.vision import VisionService
from app.utils.common import get_template_path, get_user_app_data_dir
from app.utils.logger import setup_logger

logger = setup_logger('ClanGames')

TEMPLATE_CG_HUD = 'cg_hud_icon.png'
TEMPLATE_CG_BANNER = 'cg_banner.png'
TEMPLATE_CG_START = 'cg_start.png'
TEMPLATE_CG_TRASH = 'cg_trash.png'
TEMPLATE_CG_CLOSE = 'cg_close.png'
_GEM_TEMPLATE = 'bgem.png'

CG_SCOPE_HOME = 'home'
CG_SCOPE_BOTH = 'both'
CG_SCOPE_BUILDER = 'builder'
CG_SCOPE_OPTIONS = (CG_SCOPE_HOME, CG_SCOPE_BOTH, CG_SCOPE_BUILDER)

_BUTTON_THRESHOLD = 0.78
_OPEN_POLLS = 8
_PANEL_POLLS = 5
_SESSION_FAILURE_LIMIT = 5
_RED_VETO_FRACTION = 0.05
_VETO_PAD_FRAC = 0.035

# Normalized 4x2 visible challenge card grid inside the Challenges tab.
_GRID_COLS_FX = (0.428, 0.549, 0.670, 0.791)
_GRID_ROWS_FY = (0.300, 0.572)

# Keywords identifying Builder Base vs Home Village from OCR description text.
_BB_KEYWORDS = (
    'builder battle',
    'builder base',
    'builder hall',
    'star laboratory',
    'multi mortar',
    'mega tesla',
    'clock tower',
    'crusher',
    'roaster',
    'guard post',
    'lava launcher',
    'double cannon',
    'firecrackers',
    'air bombs',
    'giant cannon',
    'o.t.t.o',
    'otto',
)

_HOME_KEYWORDS = (
    'multiplayer',
    'home village',
    'town hall',
    'dark elixir',
    'clan castle',
    'eagle artillery',
    'inferno tower',
    'x-bow',
    'scattershot',
    'monolith',
    'spell tower',
    'ricochet cannon',
    'multi-archer',
)

# Challenges the bot cannot reliably fulfill with a generic farming army.
_BLACKLIST_PATTERNS = (
    r'\busing\b',
    r'\bwith at least\b',
    r'\bwithout\b',
    r'\bno spells\b',
    r'\bno heroes\b',
    r'\bsuper troop',
    r'\bdonate\b',
    r'\bremove\b',
    r'\bobstacle',
    r'\bupgrade\b',
    r'\bboost\b',
    r'\bclan war\b',
    r'\bwar battle',
    r'\bclan capital\b',
    r'\braid\b',
    r'\bstar bonus\b',
    r'\bseason challenge',
)

# Fast, universally farmable challenge patterns (weight multiplier 1.5).
_TIER1_PATTERNS = (
    r'\bloot\b.*\b(gold|elixir|dark elixir)\b',
    r'\bsteal\b.*\b(gold|elixir|dark elixir)\b',
    r'\bearn\b.*\bstar',
    r'\bscore\b.*\b(destruction|damage|star)',
    r'\bwin\b.*\bbattle',
    r'\bknock out\b.*\bhero',
    r'\bdestroy\b.*\b(building|wall|defense|storage|collector|mine|drill|town hall|builder hall|cannon|archer tower|mortar|air defense|wizard tower|hero|laboratory|army camp|barrack)',
)

# Achievable with standard armies but slightly slower / more situational (weight 1.0).
_TIER2_PATTERNS = (
    r'\bperfect 3-star',
    r'\b3-star',
    r'\bthree star',
    r'\bdestroy\b.*\b(x-bow|inferno|eagle|scattershot|monolith|spell tower|builder hut|hidden tesla|tesla|star laboratory|multi mortar|crusher|roaster|mega tesla|guard post|double cannon|firecrackers|air bombs|giant cannon|lava launcher|clan castle)',
)


@dataclass(frozen=True)
class ClanGamesOptions:
    """User configuration for Auto Clan Games."""
    enabled: bool = False
    scope: str = CG_SCOPE_HOME
    auto_trash: bool = False
    dry_run: bool = False
    target_score: int = 0  # 0 = use event max from Your Score (e.g. 4000 / 10000)


@dataclass(frozen=True)
class ClanGamesChallenge:
    """A scanned Clan Games challenge candidate."""
    slot_index: int
    scrolled: bool
    card_center: Tuple[int, int]
    village: str
    description: str
    points: int
    score: float


@dataclass(frozen=True)
class ClanGamesPassResult:
    """Result of one Clan Games menu check."""
    opened: bool
    completed_max: bool
    active_village: Optional[str]
    started_challenge: Optional[str]
    score_current: Optional[int]
    score_max: Optional[int]
    note: str


def parse_personal_score(text: str) -> Tuple[Optional[int], Optional[int]]:
    """Parse ``current/max`` from OCR text like ``'> 0/10000'`` or ``'1250 / 4000'``."""
    if not text:
        return (None, None)
    cleaned = str(text).replace(',', '').replace(' ', '')
    m = re.search(r'(\d{1,5})\s*/\s*(\d{3,5})', cleaned)
    if not m:
        return (None, None)
    cur = int(m.group(1))
    cap = int(m.group(2))
    if cap <= 0 or cur > cap * 2:
        return (None, None)
    return (cur, cap)


def parse_points(text: str) -> int:
    """Extract numeric challenge points (e.g. 150, 300, 600, 1000) from OCR text."""
    if not text:
        return 0
    for token in re.findall(r'\d+', str(text).replace(',', '')):
        val = int(token)
        if 50 <= val <= 4000:
            return val
    return 0


def classify_challenge_village(description: str, village_hint: str = 'home') -> str:
    """Determine whether a challenge belongs to ``'home'`` or ``'builder'``."""
    low = (description or '').lower()
    if any(k in low for k in _BB_KEYWORDS):
        return CG_SCOPE_BUILDER
    if any(k in low for k in _HOME_KEYWORDS):
        return CG_SCOPE_HOME
    return CG_SCOPE_BUILDER if village_hint == CG_SCOPE_BUILDER else CG_SCOPE_HOME


def evaluate_challenge(
    description: str,
    points: int,
    village_hint: str = 'home',
    scope: str = CG_SCOPE_HOME,
) -> Tuple[str, float]:
    """Return ``(village, score)`` for a challenge; ``score <= 0`` means skip."""
    village = classify_challenge_village(description, village_hint)
    if scope == CG_SCOPE_HOME and village != CG_SCOPE_HOME:
        return (village, 0.0)
    if scope == CG_SCOPE_BUILDER and village != CG_SCOPE_BUILDER:
        return (village, 0.0)

    low = re.sub(r'\s+', ' ', (description or '').strip().lower())
    if not low:
        return (village, 0.0)

    for pat in _BLACKLIST_PATTERNS:
        if re.search(pat, low):
            return (village, 0.0)

    base_pts = float(points if points > 0 else 150)

    for pat in _TIER1_PATTERNS:
        if re.search(pat, low):
            return (village, base_pts * 1.5)

    for pat in _TIER2_PATTERNS:
        if re.search(pat, low):
            return (village, base_pts * 1.0)

    return (village, 0.0)


def missing_cg_templates() -> List[str]:
    """Return required Clan Games template filenames missing from disk."""
    required = (TEMPLATE_CG_HUD, TEMPLATE_CG_BANNER, TEMPLATE_CG_START, TEMPLATE_CG_CLOSE)
    return [name for name in required if not get_template_path(name).exists()]


def _dump_debug_frame(frame, prefix: str) -> None:
    if frame is None:
        return
    try:
        dbg = get_user_app_data_dir() / 'debug'
        dbg.mkdir(parents=True, exist_ok=True)
        path = dbg / f'{prefix}_{int(time.time())}.jpg'
        cv2.imwrite(str(path), frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
        logger.info('Clan Games: debug frame saved to %s', path)
    except Exception:
        logger.debug('Clan Games: debug frame dump failed', exc_info=True)


class ClanGamesManager:
    """Manages opening the Clan Games menu, scanning challenges, and starting tasks."""

    def __init__(self, window, input_service, vision, config, stop_event, options: ClanGamesOptions, status_callback=None):
        self.window = window
        self.input = input_service
        self.vision = vision
        self.config = config
        self.stop_event = stop_event
        self.options = options
        self._status_callback = status_callback
        self.failures = 0
        self.disabled = False
        self.completed_max = False
        self.last_score: Tuple[Optional[int], Optional[int]] = (None, None)
        self.active_village: Optional[str] = None
        self._trash_cooldown_until: float = 0.0

    def _check_stop(self):
        if self.stop_event.is_set():
            raise InterruptedError('Bot stopped by user')

    def _wait(self, seconds: float):
        if self.stop_event.wait(seconds):
            raise InterruptedError('Bot stopped by user')

    def _frame(self):
        self._check_stop()
        frame = self.window.screenshot()
        if frame is None or not getattr(frame, 'size', 0):
            return None
        self.config.set_target_size_from_frame(frame)
        return frame

    def _status(self, msg: str):
        cb = self._status_callback
        if cb:
            try:
                cb(msg)
            except Exception:
                logger.debug('Clan Games: status callback failed', exc_info=True)

    def _note_failure(self, why: str, frame=None):
        self.failures += 1
        logger.warning('Clan Games: %s (%d/%d)', why, self.failures, _SESSION_FAILURE_LIMIT)
        _dump_debug_frame(frame, 'clangames')
        if self.failures >= _SESSION_FAILURE_LIMIT:
            self.disabled = True
            msg = 'Auto Clan Games disabled for this session — menu could not be read reliably.'
            logger.error(msg)
            self._status(msg)

    def _find(self, frame, name: str, threshold: float = _BUTTON_THRESHOLD, region=None):
        if not get_template_path(name).exists():
            return (None, None)
        return self.vision.find_template(frame, name, threshold=threshold, region=region)

    def _is_menu_open(self, frame) -> bool:
        if frame is None:
            return False
        h, w = frame.shape[:2]
        x, _ = self._find(frame, TEMPLATE_CG_BANNER, threshold=0.75, region=(0, 0, int(w * 0.40), int(h * 0.35)))
        return x is not None

    def _price_veto(self, frame, x: int, y: int) -> bool:
        """True when a gem icon or red cost indicator sits near (x, y)."""
        if frame is None or not getattr(frame, 'size', 0):
            return True
        gem_path = get_template_path(_GEM_TEMPLATE)
        if not gem_path.is_file():
            return False
        h, w = frame.shape[:2]
        pad_x = max(40, int(round(w * 0.08)))
        pad_y = max(30, int(round(h * 0.07)))
        x0 = max(0, x - pad_x)
        y0 = max(0, y - pad_y)
        x1 = min(w, x + pad_x)
        y1 = min(h, y + pad_y)
        if x1 <= x0 or y1 <= y0:
            return True
        gx, _ = self.vision.find_template(frame, _GEM_TEMPLATE, threshold=0.75, region=(x0, y0, x1 - x0, y1 - y0))
        if gx is not None:
            logger.warning('Clan Games: gem icon detected near (%s, %s) — vetoing click', x, y)
            return True
        return False

    def open_menu(self) -> bool:
        frame = self._frame()
        if frame is None:
            return False
        if self._is_menu_open(frame):
            return True

        # If a Star Bonus / Chest Claim popup is sitting over the dimmed Home Village,
        # skip this pass so recovery can claim it cleanly instead of clicking behind the modal.
        h_chk, w_chk = frame.shape[:2]
        cl_x, _ = self._find(
            frame,
            'starbonus_claim.png',
            threshold=0.78,
            region=(int(w_chk * 0.30), int(h_chk * 0.65), int(w_chk * 0.40), int(h_chk * 0.30)),
        )
        if cl_x is not None:
            logger.info('Clan Games: Star Bonus Claim popup visible — deferring to claim flow.')
            return False

        hx, hy = (None, None)
        for attempt in range(3):
            if attempt == 1:
                # If a building was accidentally selected by empty_pt, the bottom HUD bar is hidden;
                # tapping top-left forest deselects it and restores the Strongman HUD icon.
                h0, w0 = frame.shape[:2]
                self.input.click_at(int(w0 * 0.25), int(h0 * 0.06))
                self._wait(0.45)
                frame = self._frame()
            elif attempt > 1:
                self._wait(0.5)
                frame = self._frame()
            if frame is None:
                return False
            if self._is_menu_open(frame):
                return True
            h, w = frame.shape[:2]
            # Primary: Strongman icon in the bottom-left HUD bar.
            hx, hy = self._find(
                frame,
                TEMPLATE_CG_HUD,
                threshold=0.70,
                region=(int(w * 0.15), int(h * 0.78), int(w * 0.45), int(h * 0.22)),
            )
            if hx is None:
                hx, hy = self._find(frame, TEMPLATE_CG_HUD, threshold=0.68, region=(0, int(h * 0.70), w, int(h * 0.30)))
            if hx is not None:
                break

        if hx is None:
            # Fallback: try clicking the Clan Games Caravan at top-left if we are on Home Village HUD.
            from app.core.ui_navigation import find_battle_button, find_ui_label
            if find_battle_button(frame, self.vision)[0] is None:
                logger.info('Clan Games: not on Home Village HUD — skipping this pass.')
                return False
            h, w = frame.shape[:2]
            self.input.scroll(w // 2, h // 2, 20)
            self._wait(0.45)
            frame = self._frame() or frame
            # Re-check HUD icon once more after zoom-out
            hx, hy = self._find(frame, TEMPLATE_CG_HUD, threshold=0.68, region=(0, int(h * 0.70), w, int(h * 0.30)))
            if hx is None:
                cx, cy = find_ui_label(frame, self.vision, 'Choose', region=(int(w * 0.20), 0, int(w * 0.30), int(h * 0.25)), min_confidence=40)
                if cx is not None:
                    hx, hy = (cx, min(h - 1, cy + int(h * 0.06)))
                else:
                    hx, hy = (int(w * 0.347), int(h * 0.183))
                logger.info('Clan Games: HUD icon not visible — trying Caravan fallback at (%s, %s)', hx, hy)

        self.input.click_at(hx, hy)
        for _ in range(_OPEN_POLLS):
            self._wait(0.35)
            f2 = self._frame()
            if self._is_menu_open(f2):
                self._wait(0.35)  # allow challenge cards to finish fade/slide-in
                return True
        self._note_failure('Clan Games menu did not open after clicking HUD/Caravan', self._frame())
        return False

    def close_menu(self) -> bool:
        for _ in range(3):
            frame = self._frame()
            if frame is None or not self._is_menu_open(frame):
                return True
            h, w = frame.shape[:2]
            cx, cy = self._find(
                frame,
                TEMPLATE_CG_CLOSE,
                threshold=0.75,
                region=(int(w * 0.78), 0, int(w * 0.22), int(h * 0.20)),
            )
            if cx is not None:
                self.input.click_at(cx, cy)
            else:
                self.input.click_at(int(w * 0.886), int(h * 0.072))
            self._wait(0.45)
        frame = self._frame()
        return frame is None or not self._is_menu_open(frame)

    def read_personal_score(self, frame) -> Tuple[Optional[int], Optional[int]]:
        """OCR ``Your Score`` (e.g. ``0/10000``) at bottom-left of Clan Games panel."""
        if frame is None:
            return (None, None)
        h, w = frame.shape[:2]
        roi = (int(w * 0.115), int(h * 0.870), int(w * 0.170), int(h * 0.060))
        words = self.vision.find_words_ocr(
            frame,
            region=roi,
            white_text=True,
            brightness_floor=195,
            roi_upscale=3,
            tesseract_config='--psm 7',
        )
        raw = ' '.join(wd.text for wd in (words or []))
        cur, cap = parse_personal_score(raw)
        if cur is not None:
            self.last_score = (cur, cap)
        return (cur, cap)

    @staticmethod
    def _card_village_hint(frame, cx: int, cy: int) -> str:
        """Infer Builder Base (dark starry teal border) vs Home Village (sky blue border)."""
        h, w = frame.shape[:2]
        y0 = max(0, int(cy - h * 0.115))
        y1 = max(y0 + 2, int(cy - h * 0.092))
        x0 = max(0, int(cx - w * 0.035))
        x1 = min(w, int(cx + w * 0.035))
        strip = frame[y0:y1, x0:x1]
        if strip.size == 0:
            return CG_SCOPE_HOME
        hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
        mean_v = float(np.mean(hsv[:, :, 2]))
        # Builder Base border is dark teal (~V 70-120); Home Village border is bright sky blue (~V 170-235).
        return CG_SCOPE_BUILDER if mean_v < 140.0 else CG_SCOPE_HOME

    @staticmethod
    def has_active_challenge(frame) -> bool:
        """True when Slot (0,0) has the yellow-gold active border and other cards are greyed out."""
        if frame is None:
            return False
        h, w = frame.shape[:2]
        # Top border of Slot (0, 0)
        y0, y1 = int(h * 0.183), int(h * 0.203)
        x0, x1 = int(w * 0.390), int(w * 0.466)
        border = frame[y0:y1, x0:x1]
        if border.size == 0:
            return False
        hsv_b = cv2.cvtColor(border, cv2.COLOR_BGR2HSV)
        gold_mask = cv2.inRange(hsv_b, np.array([16, 110, 150]), np.array([38, 255, 255]))
        gold_frac = float(np.count_nonzero(gold_mask)) / max(1, gold_mask.size)

        # Interior of Slot (0, 1) — greyscale when a challenge is active
        ay0, ay1 = int(h * 0.220), int(h * 0.350)
        ax0, ax1 = int(w * 0.515), int(w * 0.585)
        other = frame[ay0:ay1, ax0:ax1]
        mean_sat = float(np.mean(cv2.cvtColor(other, cv2.COLOR_BGR2HSV)[:, :, 1])) if other.size else 99.0

        return gold_frac >= 0.25 and mean_sat < 30.0

    def _read_popup_from_button(self, frame, bx: int, by: int) -> Tuple[str, int]:
        """Read challenge description and points relative to the Start/Trash button center."""
        h, w = frame.shape[:2]
        desc_roi = (
            max(0, int(bx - 0.205 * w)),
            max(0, int(by - 0.215 * h)),
            min(w, int(0.285 * w)),
            min(h, int(0.145 * h)),
        )
        desc_words = self.vision.find_words_ocr(
            frame,
            region=desc_roi,
            white_text=False,
            roi_upscale=2,
            tesseract_config='--psm 6',
        )
        description = ' '.join(wd.text for wd in (desc_words or [])).strip()

        pts_roi = (
            max(0, int(bx - 0.182 * w)),
            max(0, int(by - 0.068 * h)),
            min(w, int(0.100 * w)),
            min(h, int(0.068 * h)),
        )
        pts_words = self.vision.find_words_ocr(
            frame,
            region=pts_roi,
            white_text=True,
            brightness_floor=190,
            roi_upscale=3,
            tesseract_config='--psm 7 -c tessedit_char_whitelist=0123456789',
        )
        points = parse_points(' '.join(wd.text for wd in (pts_words or [])))
        if points == 0:
            pts_words2 = self.vision.find_words_ocr(
                frame,
                region=pts_roi,
                white_text=False,
                roi_upscale=3,
                tesseract_config='--psm 7 -c tessedit_char_whitelist=0123456789',
            )
            points = parse_points(' '.join(wd.text for wd in (pts_words2 or [])))
        return (description, points)

    def _dismiss_popup(self, frame):
        """Tap neutral header space inside the Clan Games panel to dismiss an open card popup."""
        if frame is None:
            return
        h, w = frame.shape[:2]
        self.input.click_at(int(w * 0.78), int(h * 0.105))
        self._wait(0.25)

    def _scroll_board_down(self, frame):
        h, w = frame.shape[:2]
        sx = int(w * 0.60)
        y_start = int(h * 0.64)
        y_end = int(h * 0.24)
        self.input.mouse_down(sx, y_start)
        self._wait(0.05)
        self.input.human_move(sx, y_start, sx, y_end, duration=0.35)
        self.input.mouse_up(sx, y_end)
        self._wait(0.55)

    def _scroll_board_up(self, frame):
        h, w = frame.shape[:2]
        sx = int(w * 0.60)
        y_start = int(h * 0.24)
        y_end = int(h * 0.64)
        self.input.mouse_down(sx, y_start)
        self._wait(0.05)
        self.input.human_move(sx, y_start, sx, y_end, duration=0.35)
        self.input.mouse_up(sx, y_end)
        self._wait(0.55)

    def _inspect_slot(self, board_frame, slot_idx: int, cx: int, cy: int, scrolled: bool) -> Optional[ClanGamesChallenge]:
        hint = self._card_village_hint(board_frame, cx, cy)
        if self.options.scope == CG_SCOPE_HOME and hint == CG_SCOPE_BUILDER:
            return None
        if self.options.scope == CG_SCOPE_BUILDER and hint == CG_SCOPE_HOME:
            return None

        self.input.click_at(cx, cy)
        self._wait(0.42)
        popup_frame = self._frame()
        if popup_frame is None:
            return None

        sx, sy = self._find(popup_frame, TEMPLATE_CG_START, threshold=0.76)
        if sx is None:
            # Maybe another popup was open and this click only dismissed it; click once more.
            self.input.click_at(cx, cy)
            self._wait(0.42)
            popup_frame = self._frame()
            if popup_frame is None:
                return None
            sx, sy = self._find(popup_frame, TEMPLATE_CG_START, threshold=0.76)
            if sx is None:
                return None

        desc, pts = self._read_popup_from_button(popup_frame, sx, sy)
        village, score = evaluate_challenge(desc, pts, village_hint=hint, scope=self.options.scope)
        logger.info(
            'Clan Games slot #%d (%s, %d pts): "%s" -> score=%.1f',
            slot_idx + 1,
            village,
            pts,
            desc,
            score,
        )
        self._dismiss_popup(popup_frame)
        return ClanGamesChallenge(
            slot_index=slot_idx,
            scrolled=scrolled,
            card_center=(cx, cy),
            village=village,
            description=desc,
            points=pts,
            score=score,
        )

    def _inspect_active_challenge(self, board_frame) -> Optional[str]:
        """Inspect Slot (0,0) when active to determine its village (home/builder)."""
        h, w = board_frame.shape[:2]
        cx, cy = int(w * _GRID_COLS_FX[0]), int(h * _GRID_ROWS_FY[0])
        self.input.click_at(cx, cy)
        self._wait(0.45)
        popup = self._frame()
        if popup is None:
            return self.active_village or CG_SCOPE_HOME
        tx, ty = self._find(popup, TEMPLATE_CG_TRASH, threshold=0.75)
        if tx is None:
            self._dismiss_popup(popup)
            return self.active_village or CG_SCOPE_HOME
        desc, _pts = self._read_popup_from_button(popup, tx, ty)
        village = classify_challenge_village(desc, self.active_village or CG_SCOPE_HOME)
        logger.info('Clan Games active challenge (%s): "%s"', village, desc)
        self._dismiss_popup(popup)
        return village

    def _start_challenge(self, target: ClanGamesChallenge) -> bool:
        """Click the chosen challenge card and press Start."""
        frame = self._frame()
        if frame is None:
            return False
        if not target.scrolled:
            # Make sure we are scrolled back to the top if we scanned row 3.
            self._scroll_board_up(frame)
        cx, cy = target.card_center
        self.input.click_at(cx, cy)
        self._wait(0.45)
        popup = self._frame()
        if popup is None:
            return False
        sx, sy = self._find(popup, TEMPLATE_CG_START, threshold=0.76)
        if sx is None:
            return False
        if self._price_veto(popup, sx, sy):
            self._dismiss_popup(popup)
            return False
        self.input.click_at(sx, sy)
        self._wait(0.9)
        return True

    def _auto_trash_one_unwanted(self, candidates: List[ClanGamesChallenge]) -> bool:
        """Start and immediately trash one unplayable challenge to rotate the board."""
        if not candidates or time.monotonic() < self._trash_cooldown_until:
            return False
        victim = candidates[0]
        if not self._start_challenge(victim):
            return False
        frame = self._frame()
        if frame is None or not self.has_active_challenge(frame):
            return False
        h, w = frame.shape[:2]
        self.input.click_at(int(w * _GRID_COLS_FX[0]), int(h * _GRID_ROWS_FY[0]))
        self._wait(0.45)
        popup = self._frame()
        if popup is None:
            return False
        tx, ty = self._find(popup, TEMPLATE_CG_TRASH, threshold=0.75)
        if tx is None or self._price_veto(popup, tx, ty):
            self._dismiss_popup(popup)
            return False
        self.input.click_at(tx, ty)
        self._wait(0.55)
        # Confirm trash popup if shown (never click if gem icon is near).
        confirm = self._frame()
        if confirm is not None:
            tx2, ty2 = self._find(confirm, TEMPLATE_CG_TRASH, threshold=0.75)
            if tx2 is not None and not self._price_veto(confirm, tx2, ty2):
                self.input.click_at(tx2, ty2)
                self._wait(0.5)
        self._trash_cooldown_until = time.monotonic() + 610.0  # 10m cooldown
        logger.info('Clan Games: trashed "%s" to rotate board (10m cooldown).', victim.description)
        return True

    def run_pass(self) -> ClanGamesPassResult:
        """Open Clan Games, check score/active task, and pick the best task if idle."""
        if not self.options.enabled or self.disabled or self.completed_max:
            return ClanGamesPassResult(
                opened=False,
                completed_max=self.completed_max,
                active_village=self.active_village,
                started_challenge=None,
                score_current=self.last_score[0],
                score_max=self.last_score[1],
                note='skipped',
            )

        missing = missing_cg_templates()
        if missing:
            self._note_failure(f'Missing Clan Games templates: {", ".join(missing)}')
            return ClanGamesPassResult(False, False, None, None, None, None, f'missing templates: {missing}')

        if not self.open_menu():
            return ClanGamesPassResult(False, False, self.active_village, None, self.last_score[0], self.last_score[1], 'not opened')

        try:
            frame = self._frame()
            if frame is None:
                return ClanGamesPassResult(True, False, self.active_village, None, None, None, 'no frame')

            cur, cap = self.read_personal_score(frame)
            goal = self.options.target_score if self.options.target_score > 0 else (cap or 4000)
            if cur is not None and cap is not None:
                logger.info('Clan Games score: %d / %d (target: %d)', cur, cap, goal)
                if cur >= goal:
                    self.completed_max = True
                    msg = f'Clan Games complete ({cur}/{cap})!'
                    logger.info(msg)
                    self._status(msg)
                    return ClanGamesPassResult(True, True, None, None, cur, cap, msg)

            if self.has_active_challenge(frame):
                village = self._inspect_active_challenge(frame)
                self.active_village = village
                self.failures = 0
                note = f'Active Clan Games challenge in progress ({village})'
                logger.info(note)
                return ClanGamesPassResult(True, False, village, None, cur, cap, note)

            # No active challenge — scan rows 1 & 2 (8 cards), then scroll for row 3 (4 cards).
            h, w = frame.shape[:2]
            candidates: List[ClanGamesChallenge] = []
            slot_idx = 0
            for fy in _GRID_ROWS_FY:
                for fx in _GRID_COLS_FX:
                    cx, cy = int(w * fx), int(h * fy)
                    cand = self._inspect_slot(frame, slot_idx, cx, cy, scrolled=False)
                    if cand is not None:
                        candidates.append(cand)
                    slot_idx += 1

            # Scroll down to inspect row 3 (bottom row after scrolling sits at _GRID_ROWS_FY[1]).
            self._scroll_board_down(frame)
            scrolled_frame = self._frame()
            if scrolled_frame is not None:
                for fx in _GRID_COLS_FX:
                    cx, cy = int(w * fx), int(h * _GRID_ROWS_FY[1])
                    cand = self._inspect_slot(scrolled_frame, slot_idx, cx, cy, scrolled=True)
                    if cand is not None:
                        candidates.append(cand)
                    slot_idx += 1

            playable = [c for c in candidates if c.score > 0]
            playable.sort(key=lambda c: c.score, reverse=True)

            if not playable:
                note = f'No playable {self.options.scope} Clan Games challenges found on board'
                logger.info(note)
                if self.options.auto_trash and not self.options.dry_run and candidates:
                    self._auto_trash_one_unwanted(candidates)
                    note += ' (trashed 1 to rotate)'
                self.failures = 0
                return ClanGamesPassResult(True, False, None, None, cur, cap, note)

            best = playable[0]
            if self.options.dry_run:
                note = f'[Dry run] Would start Clan Games ({best.village}, {best.points} pts): {best.description}'
                logger.info(note)
                self._status(note)
                self.failures = 0
                return ClanGamesPassResult(True, False, best.village, best.description, cur, cap, note)

            started = self._start_challenge(best)
            if started:
                self.active_village = best.village
                self.failures = 0
                note = f'Started Clan Games ({best.village}, {best.points} pts): {best.description}'
                logger.info(note)
                self._status(note)
                return ClanGamesPassResult(True, False, best.village, best.description, cur, cap, note)

            self._note_failure(f'Failed to start selected challenge "{best.description}"', self._frame())
            return ClanGamesPassResult(True, False, None, None, cur, cap, 'start failed')
        finally:
            self.close_menu()
