import subprocess
import sys
import os
import threading

# ============================================
# НАСТРОЙКИ ДИСПЛЕЯ
# ============================================
DISPLAY_INDEX = 0  # 0=HDMI-1, 1=HDMI-2.

# Set environment variables for display and GUI backend BEFORE importing cv2/pygame
if sys.platform.startswith('linux'):
    # Force Qt5 backend for better fullscreen support if using OpenCV
    os.environ.setdefault('QT_QPA_PLATFORM', 'xcb')
    # Disable window decorations hint
    os.environ.setdefault('QT_WAYLAND_DISABLE_WINDOWDECORATION', '1')
    # SDL (pygame) display settings - select which display to use
    os.environ['SDL_VIDEO_FULLSCREEN_DISPLAY'] = str(DISPLAY_INDEX)
    os.environ['SDL_VIDEO_FULLSCREEN_HEAD'] = str(DISPLAY_INDEX)
    os.environ['SDL_VIDEO_WINDOW_POS'] = '0,0'

import cv2
import mediapipe as mp
import numpy as np
from datetime import datetime
import math
import random
import time
import logging
import platform
import configparser

# Try to import pygame for fullscreen display
try:
    import pygame
    PYGAME_AVAILABLE = True
except ImportError:
    PYGAME_AVAILABLE = False

# Try to import tkinter for fullscreen display (very reliable on Linux)
try:
    import tkinter as tk
    from PIL import ImageTk, Image, ImageDraw, ImageFont
    TKINTER_AVAILABLE = True
except ImportError:
    TKINTER_AVAILABLE = False
    try:
        from PIL import ImageFont, ImageDraw, Image
    except ImportError:
        ImageFont = ImageDraw = Image = None

try:
    from PIL import ImageFont, ImageDraw, Image
except ImportError:
    ImageFont = ImageDraw = Image = None

BACKGROUND_PATH = r"background.png"

# ============================================
# НАСТРОЙКИ КАМЕРЫ - МЕНЯЙТЕ ЗДЕСЬ
# ============================================
# Поворот камеры: 0, 90, 180 или 270 градусов
CAMERA_ROTATION = 270
# Зеркальное отражение: True или False
CAMERA_MIRROR = True
# ============================================


def start_monitor_agent():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    agent_path = os.path.join(script_dir, "monitor_agent.py")

    subprocess.Popen(
        [sys.executable, agent_path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True
    )

# где-нибудь в начале
start_monitor_agent()

class BackgroundRemover:
    """Keeps the person silhouette and places it over a static icy background."""
    def __init__(self, path: str, width: int, height: int) -> None:
        # model_selection=0 is faster (General), 1 is Landscape (Slower but more accurate)
        self.segmenter = mp.solutions.selfie_segmentation.SelfieSegmentation(model_selection=0)
        bg = cv2.imread(path)
        if bg is None:
            gradient = np.linspace(240, 120, height, dtype=np.uint8)
            bg = np.dstack([gradient] * 3)
            print(f"⚠️ Could not load {path}, using gradient fallback.")
        else:
            print(f"✅ Loaded background: {path}")
        self.background = cv2.resize(bg, (width, height))
        self.background_f = self.background.astype(np.float32)
        self.prev_mask = None

    def apply(self, frame: np.ndarray) -> np.ndarray:
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        raw_mask = self.segmenter.process(rgb).segmentation_mask.astype(np.float32)
        
        # Temporal smoothing to reduce flickering
        if self.prev_mask is None:
            self.prev_mask = raw_mask
        else:
            # Stronger smoothing to prevent jitter during fast movements
            self.prev_mask = self.prev_mask * 0.7 + raw_mask * 0.3
            raw_mask = self.prev_mask

        # Light smoothing instead of heavy morphology
        mask_smoothed = cv2.GaussianBlur(raw_mask, (5, 5), 0)
        binary = (mask_smoothed > 0.4).astype(np.uint8)
        kernel = np.ones((3, 3), np.uint8)
        refined = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel, iterations=1)

        # Soft feather without halo
        soft_mask = cv2.GaussianBlur(refined.astype(np.float32), (11, 11), 0)
        soft_mask = np.clip(soft_mask, 0.0, 1.0)
        soft_mask = soft_mask[..., None]
        fg = frame.astype(np.float32)
        bg = self.background_f
        composed = fg * soft_mask + bg * (1.0 - soft_mask)
        return composed.astype(np.uint8)

    def close(self) -> None:
        self.segmenter.close()

class Hand:
    """Represents a tracked hand with its own state"""
    COLORS = [(0, 255, 0), (255, 0, 255), (0, 255, 255), (255, 128, 0)]
    
    def __init__(self, hand_id: int):
        self.id = hand_id
        self.color = self.COLORS[hand_id % len(self.COLORS)]
        self.position = None
        self.prev_position = None
        self.is_fist = False
        self.is_open = False
        self.has_cube = False
        self.last_seen = time.time()
        self.velocity = (0, 0)
        self.speed = 0
        self.position_history = []
        self.updated_this_frame = False
        
    def update(self, position, is_fist, is_open):
        if self.position:
            self.prev_position = self.position
            dx = position[0] - self.position[0]
            dy = position[1] - self.position[1]
            self.velocity = (dx, dy)
            self.speed = math.sqrt(dx*dx + dy*dy)
            self.position_history.append(position)
            if len(self.position_history) > 5:
                self.position_history.pop(0)
        self.position = position
        self.is_fist = is_fist
        self.is_open = is_open
        self.last_seen = time.time()
        self.updated_this_frame = True
        
    def begin_frame(self):
        self.updated_this_frame = False
        
    def finalize_frame(self):
        if not self.updated_this_frame:
            self.prev_position = self.position
            self.position = None
            self.velocity = (0, 0)
            self.speed = 0
        self.updated_this_frame = False
        
    def is_active(self, timeout=0.5):
        return time.time() - self.last_seen < timeout
    
class Player:
    """Tracks both hands of a single person"""
    def __init__(self, player_id: int):
        self.id = player_id
        self.color = Hand.COLORS[player_id % len(Hand.COLORS)]
        self.hands = {
            "Left": Hand(player_id * 10 + 0),
            "Right": Hand(player_id * 10 + 1),
        }
        self.last_seen = time.time()

    def update_hand(self, label: str, position, is_fist, is_open):
        hand = self.hands[label]
        hand.update(position, is_fist, is_open)
        self.last_seen = time.time()
        return hand

    def any_hand_active(self, timeout: float) -> bool:
        return any(h.is_active(timeout=timeout) for h in self.hands.values())

    def active_hand(self, timeout: float):
        left, right = self.hands["Left"], self.hands["Right"]
        candidates = [h for h in (left, right) if h.is_active(timeout=timeout) and h.position]
        if not candidates:
            return None
        candidates.sort(key=lambda h: h.last_seen, reverse=True)
        return candidates[0]

    def both_hands_active(self, timeout: float) -> bool:
        left, right = self.hands["Left"], self.hands["Right"]
        return (left.position and right.position and 
                left.is_active(timeout=timeout) and right.is_active(timeout=timeout))

class TrackedFace:
    """Stores face center, signature and last seen time"""
    def __init__(self, face_id: int, center, signature=None, person_id=None):
        self.id = face_id
        self.center = center
        self.signature = signature
        self.person_id = person_id
        self.last_seen = time.time()

    def update(self, center, signature=None, person_id=None):
        self.center = center
        if signature is not None:
            self.signature = signature
        if person_id is not None:
            self.person_id = person_id
        self.last_seen = time.time()

    def is_active(self, timeout: float) -> bool:
        return time.time() - self.last_seen < timeout


class PersonRecord:
    """Tracks identity, visibility and timing for one person"""
    def __init__(self, person_id: int, player: Player):
        self.id = person_id
        self.player = player
        self.face_signature = None
        self.body_signature = None
        self.first_seen = time.time()
        self.last_seen = self.first_seen
        self.visible = False
        self.last_visible_start = None
        self.total_visible_time = 0.0
        self.returned_count = 0
        self.last_exit_time = None
        self.exit_logged = False

    def start_visible(self, now: float):
        if not self.visible:
            self.visible = True
            self.last_visible_start = now

    def stop_visible(self, now: float):
        if self.visible:
            if self.last_visible_start is not None:
                self.total_visible_time += max(0.0, now - self.last_visible_start)
            self.visible = False
            self.last_exit_time = now

class FloatingElement:
    def __init__(self, text, x, y, size=1.0, color=(255, 255, 255), box_color=None):
        self.text = text
        self.x = x
        self.y = y
        self.base_x = x
        self.base_y = y
        self.size = size
        self.color = color
        self.box_color = box_color
        self.vx = random.uniform(-1, 1)
        self.vy = random.uniform(-1, 1)
        self.phase = random.uniform(0, 6.28)
        
    def update(self, frozen=False):
        if not frozen:
            self.phase += 0.05
            self.x = self.base_x + math.sin(self.phase) * 10
            self.y = self.base_y + math.cos(self.phase * 0.7) * 10
            dx = self.base_x - self.x
            dy = self.base_y - self.y
            self.x += dx * 0.02
            self.y += dy * 0.02
            
    def draw(self, frame, freeze_progress=0):
        pos_x = int(self.x)
        pos_y = int(self.y)
        if self.box_color:
            text_size = cv2.getTextSize(self.text, cv2.FONT_HERSHEY_SIMPLEX, self.size, 3)[0]
            box_padding = 15
            cv2.rectangle(frame, 
                         (pos_x - box_padding, pos_y - text_size[1] - box_padding),
                         (pos_x + text_size[0] + box_padding, pos_y + box_padding),
                         self.box_color, -1)
        cv2.putText(frame, self.text, (pos_x + 3, pos_y + 3), 
                   cv2.FONT_HERSHEY_SIMPLEX, self.size, (0, 0, 0), 4)
        cv2.putText(frame, self.text, (pos_x, pos_y), 
                   cv2.FONT_HERSHEY_SIMPLEX, self.size, self.color, 3)


class BannerAnimator:
    """Manages slide-in animation for freeze banners"""
    def __init__(self, duration=0.8):
        self.animation_active = False
        self.animation_start_time = 0.0
        self.animation_duration = duration
        self.progress = 0.0
        
    def start_animation(self, now):
        if not self.animation_active:
            self.animation_active = True
            self.animation_start_time = now
            self.progress = 0.0
            
    def stop_animation(self):
        self.animation_active = False
        self.progress = 0.0
        
    def update(self, now):
        if not self.animation_active:
            return 1.0
            
        elapsed = now - self.animation_start_time
        self.progress = min(1.0, elapsed / self.animation_duration)
        return self.get_eased_progress()

    def get_eased_progress(self):
        """Implements quadInOut easing for smoother transitions."""
        t = self.progress
        if t < 0.5:
            return 2 * t * t
        else:
            return 1 - pow(-2 * t + 2, 2) / 2

    def get_pulse_scale(self, now, frequency=1.5, amplitude=0.08):
        """Calculates a breathing/pulsation scale factor after animation ends.
        Disabled by user request."""
        return 1.0
        
        # Ease-out cubic
        eased = 1.0 - math.pow(1.0 - self.progress, 3)
        return eased


class Tele2FreezeEffect:
    def __init__(self):
        self.target_width = 504
        self.target_height = 792
        self.window_name = "Tele2 Freeze Effect"
        self.mp_hands = mp.solutions.hands
        self.hands_detector = self.mp_hands.Hands(
            static_image_mode=False, 
            max_num_hands=4,  # Limit to 4 for performance
            min_detection_confidence=0.5,  # Lower threshold for faster detection
            min_tracking_confidence=0.5
        )
        self.face_detector = mp.solutions.face_detection.FaceDetection(
            model_selection=0, 
            min_detection_confidence=0.7
        )
        self.mp_draw = mp.solutions.drawing_utils
        
        self.system_logger, self.stats_logger = self.setup_logger()

        self.MAX_PEOPLE = 4
        # Keep only the USB camera; HDMI grabbers are handled separately
        self.camera_device_order = [0]
        self.camera_labels = {0: "USB"}
        self.max_camera_attempts = None  # None = бесконечные попытки
        self.camera_retry_delay = 5.0
        self.cap = self.open_capture_with_retry()
        
        self.config = configparser.ConfigParser()
        self.load_settings()
        
        self.cube_texture = None
        self.load_cube_texture()
        self.promo_overlay = self.load_promo_overlay()
        # Top banner with auto_crop enabled
        self.banner_top = self.load_banner_image("top_text_03.png", auto_crop=True)
        self.banner_bottom = self.load_banner_image("13.png")
        self.badge_idle = self.load_banner_image("logo.png")
        # Swap qr.png for qr_47.png and use auto_crop=True because qr_47.png has large margins
        self.qr_image = self.load_banner_image("tele2_qr.png", auto_crop=True)
        self.qr_display_duration = 10.0
        self.qr_show_until = 0.0
        self.qr_ready = True
        self.item_6_image = self.load_banner_image("bottom_text_03.png", auto_crop=True)
        self.screen_overlay = self.load_banner_image("screen.png")
        self.static_logo = self.load_banner_image("logo.png")
        self.banner_animator = BannerAnimator(duration=0.8)
        self.title_qr = self.load_banner_image("title_qr_cropped.png")
        self.freeze_locked = False
        self.freeze_frame = None
        self.freeze_anchor = None
        self.background_remover = BackgroundRemover(BACKGROUND_PATH, self.target_width, self.target_height)

        self.tracked_players = {}
        self.player_id_counter = 0
        self.cube_owner_player_id = None
        self.cube_owner_hand_label = None
        self.hand_match_threshold = 140
        self.person_span_threshold = 400
        self.hand_timeout = 3.0
        self.face_match_threshold = 180
        self.face_timeout = 2.0
        self.tracked_faces = {}
        self.min_face_detection_confidence = 0.7
        self.min_face_size = 50
        self.face_detection_interval = 3
        self._face_skip_counter = 0

        self.freeze_progress = 0
        self.target_freeze = 0
        self.cube_visible = False
        self.cube_grabbed = False
        self.idle_mode = False
        self.last_hand_time = time.time()

        self.cube_size = 130  # Base cube size in pixels (used for scaling QR/idle badges)
        self.cube_rotation = 0
        self.cube_float_phase = 0
        self.cube_render_pos = None
        self.last_cube_anchor = None
        self.cube_position_smoothing = 0.15
        self.rotation_cache = {}

        self.two_hand_distance_threshold = 200
        self.two_hand_fade_alpha = 0.0
        self.two_hand_fade_target = 0.0
        self.two_hand_fade_in_duration = 3.5
        self.two_hand_fade_out_duration = 1.5
        self.two_hand_hold_intent = False
        self.two_hand_hold_confidence = 0.0
        self.two_hand_hold_activate_threshold = 0.5
        self.two_hand_hold_release_threshold = 0.3
        self.two_hand_hold_speed_threshold = 20.0
        self.two_hand_hold_release_delay = 0.3
        self.two_hand_hold_last_change = 0.0
        self.two_hand_hold_center = None
        self.two_hand_hold_last_change = 0.0
        self.freeze_wave_softness = 0.2
        self.freeze_anim_start_pos = None
        self.freeze_anim_start_time = 0.0

        self.face_similarity_threshold = 0.6
        self.grace_short = 5.0
        self.grace_medium = 60.0
        self.grace_long = 300.0
        self.people = {}
        self.unique_people_count = 0
        self.face_centers = {}
        self.timeline = []
        self.currently_visible = 0
        self.enable_stats_event_logging = False
        self.font_cache = {}
        self.font_path = self._resolve_font_path()
        self.last_frame_time = time.time()

        self.elements = []

        self.players_seen = set()
        self.players_interacted = set()
        self.total_transfers = 0
        self.session_start = datetime.now()
        self.last_active_two_hand_count = 0
        self.last_stats_report = time.time()
        self.stats_report_interval = 30
        self.session_summary_logged = False
        self.debug_mode = True
        self.system_logger.info("Multi-User Cube Passing System Initialized")
        self.system_logger.info("Controls: up to 4 people, OPEN PALM=grab, TWO HANDS=freeze, Q=quit")

    def load_settings(self):
        settings_path = os.path.join(os.path.dirname(__file__), "settings.ini")
        if not os.path.exists(settings_path):
            self.system_logger.warning("settings.ini not found, using defaults")
            return

        try:
            self.config.read(settings_path)
            
            # Freeze Section
            self.two_hand_fade_in_duration = self.config.getfloat("Freeze", "fade_in_duration", fallback=2.6)
            self.two_hand_fade_out_duration = self.config.getfloat("Freeze", "fade_out_duration", fallback=1.5)
            self.freeze_wave_softness = self.config.getfloat("Freeze", "wave_softness", fallback=0.2)
            self.freeze_anim_duration = self.config.getfloat("Freeze", "animation_duration", fallback=0.8)

            # General Section - Camera orientation
            self.camera_rotation = self.config.getint("General", "camera_rotation", fallback=0)
            self.camera_mirror = self.config.getboolean("General", "camera_mirror", fallback=True)
            
            # Cube Section
            self.cube_size = self.config.getint("Cube", "base_size", fallback=130)
            self.cube_position_smoothing = self.config.getfloat("Cube", "position_smoothing", fallback=0.15)
            self.cube_opacity = self.config.getint("Cube", "opacity", fallback=170)
            
            self.system_logger.info("Settings loaded successfully")
        except Exception as e:
            self.system_logger.error(f"Error loading settings: {e}")

    def _resolve_font_path(self):
        base_dir = os.path.dirname(__file__)
        candidates = [os.path.join(base_dir, "fonts", "Tele2Sans-Bold.ttf")]
        sys_name = platform.system().lower()
        if "windows" in sys_name:
            win_font_dir = os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")
            candidates.extend([
                os.path.join(win_font_dir, "arial.ttf"),
                os.path.join(win_font_dir, "segoeui.ttf"),
            ])
        elif "linux" in sys_name:
            candidates.extend([
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
            ])
        elif "darwin" in sys_name:
            candidates.extend([
                "/Library/Fonts/Arial Unicode.ttf",
                "/System/Library/Fonts/Supplemental/Arial.ttf",
            ])
        for path in candidates:
            if path and os.path.exists(path):
                return path
        self.system_logger.warning("TTF font for Cyrillic text not found. Falling back to cv2.putText")
        return None

    def setup_logger(self):
        script_dir = os.path.dirname(os.path.abspath(__file__))
        system_logger = logging.getLogger("tele2_system")
        system_logger.setLevel(logging.INFO)
        if not system_logger.handlers:
            log_format = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            system_log_path = os.path.join(script_dir, "tele2_system.log")
            fh = logging.FileHandler(system_log_path, encoding="utf-8")
            fh.setFormatter(log_format)
            ch = logging.StreamHandler()
            ch.setFormatter(log_format)
            system_logger.addHandler(fh)
            system_logger.addHandler(ch)
        
        stats_logger = logging.getLogger("tele2_stats")
        stats_logger.setLevel(logging.INFO)
        if not stats_logger.handlers:
            log_format = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            stats_log_path = os.path.join(script_dir, "tele2_people_stats.log")
            fh = logging.FileHandler(stats_log_path, encoding="utf-8")
            fh.setFormatter(log_format)
            stats_logger.addHandler(fh)
        
        return system_logger, stats_logger

    def draw_text(self, frame, text, position, size=72, color=(255, 255, 255),
                  center=False, stroke_width=2, stroke_color=None):
        """Draw unicode text using PIL when available, fallback to cv2."""
        if not text:
            return frame
        x, y = int(position[0]), int(position[1])
        frame_h, frame_w = frame.shape[:2]
        max_text_width = max(20, frame_w - 20)

        def draw_with_cv2(scale_hint):
            scale = max(scale_hint, 0.2)
            text_size = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, stroke_width)[0]
            if text_size[0] > max_text_width:
                shrink = max_text_width / max(1, text_size[0])
                scale = max(0.2, scale * shrink)
                text_size = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, stroke_width)[0]
            draw_x, draw_y = x, y
            if center:
                draw_x -= text_size[0] // 2
                draw_y += text_size[1] // 2
            if stroke_color is not None and stroke_width > 0:
                cv2.putText(frame, text, (draw_x, draw_y), cv2.FONT_HERSHEY_SIMPLEX,
                            scale, stroke_color, stroke_width + 2)
            cv2.putText(frame, text, (draw_x, draw_y), cv2.FONT_HERSHEY_SIMPLEX,
                        scale, color, stroke_width)
            return frame

        if ImageFont is None or ImageDraw is None or Image is None or not self.font_path:
            return draw_with_cv2(max(size / 32.0, 0.5))
        font_size = size
        font = self.font_cache.get(font_size)
        if font is None:
            try:
                font = ImageFont.truetype(self.font_path, font_size)
            except OSError:
                font = None
                self.font_path = None
            self.font_cache[font_size] = font
        if font is None:
            return draw_with_cv2(max(font_size / 32.0, 0.5))
        rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        image = Image.fromarray(rgb_frame)
        draw = ImageDraw.Draw(image)
        bbox = font.getbbox(text)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]
        if text_w > max_text_width and max_text_width > 0:
            scaled_size = max(8, int(font_size * max_text_width / max(1, text_w)))
            if scaled_size < font_size:
                font_size = scaled_size
                font = self.font_cache.get(font_size)
                if font is None and self.font_path:
                    try:
                        font = ImageFont.truetype(self.font_path, font_size)
                    except OSError:
                        font = None
                        self.font_path = None
                    self.font_cache[font_size] = font
                if font is None:
                    return draw_with_cv2(max(font_size / 32.0, 0.5))
                bbox = font.getbbox(text)
                text_w = bbox[2] - bbox[0]
                text_h = bbox[3] - bbox[1]
        if center:
            x -= text_w // 2
            y -= text_h // 2
        else:
            y -= text_h
        fill = (color[2], color[1], color[0], 255)
        if stroke_color is not None and stroke_width > 0:
            stroke_fill = (stroke_color[2], stroke_color[1], stroke_color[0], 255)
            draw.text((x, y), text, font=font, fill=fill,
                      stroke_width=stroke_width, stroke_fill=stroke_fill)
        else:
            draw.text((x, y), text, font=font, fill=fill)
        frame[:] = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)
        return frame


    def draw_cube_caption(self, frame, center, cube_size):
        """Render promo PNG at top of screen."""
        is_frozen = self.cube_visible or self.freeze_locked
        if self.screen_overlay is not None and not is_frozen:
            return frame
        if self.promo_overlay is None:
            return frame
        h, w = frame.shape[:2]
        overlay = self.promo_overlay.copy()
        oh, ow = overlay.shape[:2]
        # Scale to 30% of screen width (Change 0.30 to adjust size)
        max_w = int(w * 0.80)
        scale = max_w / max(1, ow)
        nw = max_w
        nh = max(1, int(oh * scale))
        overlay = cv2.resize(overlay, (nw, nh), interpolation=cv2.INTER_AREA)
        # Position at top-right
        x = w - nw
        y = 0
        frame = self.overlay_image(frame, overlay, x, y)
        return frame

    def overlay_image(self, frame, overlay, x, y):
        """Alpha-blend overlay onto frame at integer position."""
        if overlay is None:
            return frame
        oh, ow = overlay.shape[:2]
        h, w = frame.shape[:2]
        if ow <= 0 or oh <= 0:
            return frame
        if x >= w or y >= h:
            return frame
        x = max(0, x)
        y = max(0, y)
        ow = min(ow, w - x)
        oh = min(oh, h - y)
        if ow <= 0 or oh <= 0:
            return frame
        roi = frame[y:y+oh, x:x+ow]
        ov = overlay[:oh, :ow]
        if ov.shape[2] == 3:
            roi[:] = ov
            return frame
        alpha = ov[:, :, 3:4] / 255.0
        roi[:] = (alpha * ov[:, :, :3] + (1.0 - alpha) * roi).astype(np.uint8)
        return frame

    def draw_freeze_banners(self, frame, force=False, animate=False, anim_progress=1.0):
        """Place top-left and bottom banners ONLY when freeze is locked (force=True)."""
        h, w = frame.shape[:2]
        # Only show banners when force=True (freeze locked), NOT when just cube_visible
        is_frozen = force
        
        # 1. Logic for screen.png (Pre-freeze)
        if not is_frozen:
            if self.screen_overlay is not None:
                return self.overlay_image(frame, self.screen_overlay, 0, 0)
            return frame

        # 2. Logic for Freeze stage
        now = time.time()
        # anim_progress passed from main loop
        pulse_scale = self.banner_animator.get_pulse_scale(now)

        # TOP BANNER (12.png)
        if self.banner_top is not None:
            oh, ow = self.banner_top.shape[:2]
            # Full width to match screen.png proportions
            base_scale = (int(w * 0.85)) / max(1, ow)
            
            # Apply pulse scale to base scale (currently 1.0)
            current_scale = base_scale * pulse_scale
            # Manually increase height by 30% as requested
            height_multiplier = 1.0
            nw, nh = max(1, int(ow * current_scale)), max(1, int(oh * current_scale * height_multiplier))
            
            top_overlay = cv2.resize(self.banner_top, (nw, nh), interpolation=cv2.INTER_AREA)
            
            # Animation: Slide from left with alpha fade
            y = 0
            if animate and anim_progress < 1.0:
                x = int(-nw + nw * anim_progress)
                # Alpha fade: reach 1.0 alpha faster (e.g. by progress=0.66) to emphasize sliding over dissolving
                alpha_factor = min(1.0, anim_progress * 2.5)
                if top_overlay.shape[2] == 4:
                    top_copy = top_overlay.copy()
                    top_copy[:, :, 3] = (top_copy[:, :, 3].astype(np.float32) * alpha_factor).astype(np.uint8)
                    frame = self.overlay_image(frame, top_copy, x, y)
                else:
                    frame = self.overlay_image(frame, top_overlay, x, y)
            else:
                x = 0
                frame = self.overlay_image(frame, top_overlay, x, y)

        # BOTTOM-LEFT COMPONENT (6.png)
        if self.item_6_image is not None:
            oh, ow = self.item_6_image.shape[:2]
            # Base scale: 60% of width
            base_scale = (int(w * 0.58)) / max(1, ow)
            # Apply pulse
            current_scale = base_scale * pulse_scale
            nw, nh = max(1, int(ow * current_scale)), max(1, int(oh * current_scale))
            
            overlay_6 = cv2.resize(self.item_6_image, (nw, nh), interpolation=cv2.INTER_AREA)
            
            # Position at bottom-left with a small margin as requested
            flush_margin = 6
            y = h - nh - flush_margin
            if animate and anim_progress < 1.0:
                # Increased slide distance: start from -w
                x = int(-w + (w) * anim_progress)
                # Alpha fade faster
                alpha_factor = min(1.0, anim_progress * 2.0)
                if overlay_6.shape[2] == 4:
                    overlay_copy = overlay_6.copy()
                    overlay_copy[:, :, 3] = (overlay_copy[:, :, 3].astype(np.float32) * alpha_factor).astype(np.uint8)
                    frame = self.overlay_image(frame, overlay_copy, x + flush_margin, y)
                else:
                    frame = self.overlay_image(frame, overlay_6, x + flush_margin, y)
            else:
                x = flush_margin
                frame = self.overlay_image(frame, overlay_6, x, y)

        return frame

    def draw_freeze_title(self, frame, cube_center_x, cube_center_y, cube_size):
        """Draw title_qr.png above the cube during freeze."""
        if self.title_qr is None:
            return frame
        
        # Calculate size proportional to cube or screen? 
        # User said "above cube". 
        oh, ow = self.title_qr.shape[:2]
        h, w = frame.shape[:2]
        
        # Make it slightly wider than the cube
        target_w = int(cube_size * 2.5) 
        scale = target_w / max(1, ow)
        nw, nh = max(1, int(ow * scale)), max(1, int(oh * scale))
        
        resized = cv2.resize(self.title_qr, (nw, nh), interpolation=cv2.INTER_AREA)
        
        # Position above the cube. 
        # cube_center_y is center of cube. Cube top is y - size/2.
        # We want title bottom to be slightly above cube top.
        margin = 20
        x = int(cube_center_x - nw // 2)
        y = int(cube_center_y - cube_size // 2 - nh - margin)
        
        return self.overlay_image(frame, resized, x, y)

    def draw_idle_badge(self, frame):
        """Place badge at bottom of screen."""
        if self.screen_overlay is not None:
            return frame
        if self.badge_idle is None:
            return frame
        h, w = frame.shape[:2]
        overlay = self.badge_idle.copy()
        oh, ow = overlay.shape[:2]
        # Scale larger to match screen.png proportions
        target_w = int(w * 1.40)  # <- множитель ширины logo.png
        scale = target_w / max(1, ow)
        logo_height_multiplier = 1.20  # <- множитель высоты logo.png (1.0 = 100%, 1.5 = 150%)
        nw = target_w
        nh = max(1, int(oh * scale * logo_height_multiplier))
        overlay = cv2.resize(overlay, (nw, nh), interpolation=cv2.INTER_AREA)
        # Position so bottom edge touches screen bottom
        x = 0
        y = h - nh  # This aligns bottom of overlay with bottom of screen
        frame = self.overlay_image(frame, overlay, x, y)
        return frame

    def draw_qr(self, frame, center, cube_size):
        """Replace cube with QR during full freeze."""
        if self.qr_image is None:
            return frame
        overlay = self.qr_image
        oh, ow = overlay.shape[:2]
        max_w = int(cube_size * 1.4)  # Scale QR relative to cube size
        max_h = int(cube_size * 1.4)
        scale = min(1.0, max_w / max(1, ow), max_h / max(1, oh))
        nw, nh = max(1, int(ow * scale)), max(1, int(oh * scale))
        if nw != ow or nh != oh:
            overlay = cv2.resize(overlay, (nw, nh), interpolation=cv2.INTER_AREA)
        x = int(center[0] - overlay.shape[1] / 2)
        y = int(center[1] - overlay.shape[0] / 2)
        return self.overlay_image(frame, overlay, x, y)

    def draw_qr_corner(self, frame, active, animate=False, anim_progress=1.0):
        """Place QR at bottom-right while keeping cube visible."""
        if not active or self.qr_image is None:
            return frame
        h, w = frame.shape[:2]
        overlay = self.qr_image
        oh, ow = overlay.shape[:2]
        
        # anim_progress passed from main loop

        max_w = int(w * 0.30) # Manual size adjustment (0.35 = 35% of screen width)
        max_h = int(h * 0.35)
        scale = min(1.0, max_w / max(1, ow), max_h / max(1, oh))
        nw, nh = max(1, int(ow * scale)), max(1, int(oh * scale))
        
        if nw != ow or nh != oh:
            overlay = cv2.resize(self.qr_image, (nw, nh), interpolation=cv2.INTER_AREA)
        
        margin_x = self.config.getint("Layout", "qr_margin_x", fallback=0)
        # QR vertical offset from bottom in pixels (increase to move QR higher)
        margin_y = 120
        
        target_x = max(0, w - nw - margin_x)
        y = max(0, h - nh - margin_y)
        
        if animate and anim_progress < 1.0:
            # Slide in from right (symmetric to banner from left)
            # Starts at w, ends at target_x
            x = int(w - (w - target_x) * anim_progress)
            
            # Alpha fade
            if overlay.shape[2] == 4:
                overlay_copy = overlay.copy()
                overlay_copy[:, :, 3] = (overlay_copy[:, :, 3].astype(np.float32) * anim_progress).astype(np.uint8)
                return self.overlay_image(frame, overlay_copy, x, y)
            else:
                return self.overlay_image(frame, overlay, x, y)
        else:
            return self.overlay_image(frame, overlay, target_x, y)

    def smooth_cube_position(self, target, dt):
        """Interpolate cube position to avoid visible teleportation."""
        if target is None:
            self.cube_render_pos = None
            return None
        target_vec = np.array(target, dtype=np.float32)
        if self.cube_render_pos is None:
            self.cube_render_pos = target_vec
        else:
            # Increased responsiveness: allow alpha to go higher (up to 0.8)
            alpha = np.clip(self.cube_position_smoothing * (dt * 60.0), 0.1, 0.8)
            self.cube_render_pos = (1.0 - alpha) * self.cube_render_pos + alpha * target_vec
        return tuple(int(v) for v in self.cube_render_pos)

    def get_current_screen_resolution(self):
        sys_name = platform.system().lower()
        if "windows" in sys_name:
            try:
                import ctypes
                user32 = ctypes.windll.user32
                return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
            except Exception:
                return None
        if "linux" in sys_name:
            return self.get_current_screen_resolution_xrandr()
        return None

    def _set_windows_resolution(self, width, height):
        try:
            import ctypes
            from ctypes import wintypes
        except Exception:
            return False

        DM_PELSWIDTH = 0x80000
        DM_PELSHEIGHT = 0x100000
        ENUM_CURRENT_SETTINGS = -1
        DISP_CHANGE_SUCCESSFUL = 0

        class DEVMODE(ctypes.Structure):
            _fields_ = [
                ("dmDeviceName", wintypes.WCHAR * 32),
                ("dmSpecVersion", wintypes.WORD),
                ("dmDriverVersion", wintypes.WORD),
                ("dmSize", wintypes.WORD),
                ("dmDriverExtra", wintypes.WORD),
                ("dmFields", wintypes.DWORD),
                ("dmPositionX", wintypes.LONG),
                ("dmPositionY", wintypes.LONG),
                ("dmDisplayOrientation", wintypes.DWORD),
                ("dmDisplayFixedOutput", wintypes.DWORD),
                ("dmColor", wintypes.SHORT),
                ("dmDuplex", wintypes.SHORT),
                ("dmYResolution", wintypes.SHORT),
                ("dmTTOption", wintypes.SHORT),
                ("dmCollate", wintypes.SHORT),
                ("dmFormName", wintypes.WCHAR * 32),
                ("dmLogPixels", wintypes.WORD),
                ("dmBitsPerPel", wintypes.DWORD),
                ("dmPelsWidth", wintypes.DWORD),
                ("dmPelsHeight", wintypes.DWORD),
                ("dmDisplayFlags", wintypes.DWORD),
                ("dmDisplayFrequency", wintypes.DWORD),
                ("dmICMMethod", wintypes.DWORD),
                ("dmICMIntent", wintypes.DWORD),
                ("dmMediaType", wintypes.DWORD),
                ("dmDitherType", wintypes.DWORD),
                ("dmReserved1", wintypes.DWORD),
                ("dmReserved2", wintypes.DWORD),
                ("dmPanningWidth", wintypes.DWORD),
                ("dmPanningHeight", wintypes.DWORD),
            ]

        devmode = DEVMODE()
        devmode.dmSize = ctypes.sizeof(DEVMODE)
        if ctypes.windll.user32.EnumDisplaySettingsW(None, ENUM_CURRENT_SETTINGS, ctypes.byref(devmode)) == 0:
            return False

        devmode.dmPelsWidth = width
        devmode.dmPelsHeight = height
        devmode.dmFields |= (DM_PELSWIDTH | DM_PELSHEIGHT)
        result = ctypes.windll.user32.ChangeDisplaySettingsW(ctypes.byref(devmode), 0)
        return result == DISP_CHANGE_SUCCESSFUL

    def _detect_xrandr_output(self):
        try:
            proc = subprocess.run(
                ["xrandr", "--query"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
        except FileNotFoundError:
            self.system_logger.warning("xrandr not found; cannot set display resolution")
            return None
        except Exception as e:
            self.system_logger.warning("xrandr query failed: %s", e)
            return None
        if proc.returncode != 0:
            self.system_logger.warning("xrandr query error: %s", proc.stderr.strip()[:200])
            return None
        for line in proc.stdout.splitlines():
            if " connected" in line:
                return line.split()[0]
        return None

    def _get_cvt_modeline(self, width, height, refresh=60):
        try:
            proc = subprocess.run(
                ["cvt", str(width), str(height), str(refresh)],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
        except FileNotFoundError:
            return None
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line.startswith("Modeline"):
                return line
        return None

    def _ensure_xrandr_mode(self, output, width, height):
        modeline = self._get_cvt_modeline(width, height)
        if not modeline:
            return None
        parts = modeline.split()
        if len(parts) < 3:
            return None
        mode_name = parts[1].strip('"')
        mode_args = [mode_name] + parts[2:]
        newmode = subprocess.run(
            ["xrandr", "--newmode"] + mode_args,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if newmode.returncode != 0 and "exists" not in newmode.stderr.lower():
            return None
        addmode = subprocess.run(
            ["xrandr", "--addmode", output, mode_name],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if addmode.returncode != 0 and "exists" not in addmode.stderr.lower():
            return None
        return mode_name

    def _set_xrandr_resolution(self, width, height):
        output = self._detect_xrandr_output()
        if not output:
            return False
        mode = f"{width}x{height}"
        result = subprocess.run(
            ["xrandr", "--output", output, "--mode", mode],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if result.returncode == 0:
            return True
        mode_name = self._ensure_xrandr_mode(output, width, height)
        if not mode_name:
            self.system_logger.warning("xrandr mode %s unavailable on %s", mode, output)
            return False
        result = subprocess.run(
            ["xrandr", "--output", output, "--mode", mode_name],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if result.returncode != 0:
            self.system_logger.warning("xrandr set mode failed: %s", result.stderr.strip()[:200])
            return False
        return True

    def try_set_screen_resolution(self, target_res):
        width, height = target_res
        sys_name = platform.system().lower()
        if "windows" in sys_name:
            return self._set_windows_resolution(width, height)
        if "linux" in sys_name:
            return self._set_xrandr_resolution(width, height)
        return False

    def ensure_target_resolution(self, target_res, timeout=30):
        current = self.get_current_screen_resolution()
        if current == target_res:
            return True
        if self.enforce_display_resolution:
             if self.try_set_screen_resolution(target_res):
                  return self.wait_for_target_resolution(target_res, timeout=timeout)
        return False

    def _start_stdin_listener(self):
        if not sys.stdin or not sys.stdin.isatty():
            return

        def win_reader():
            try:
                import msvcrt
            except Exception:
                return
            while not self._quit_requested:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch.lower() == "q":
                        self._quit_requested = True
                        break
                time.sleep(0.05)

        def posix_reader():
            try:
                import select
                import termios
                import tty
            except Exception:
                return
            fd = sys.stdin.fileno()
            try:
                old_settings = termios.tcgetattr(fd)
                tty.setcbreak(fd)
            except Exception:
                return
            try:
                while not self._quit_requested:
                    rlist, _, _ = select.select([sys.stdin], [], [], 0.1)
                    if rlist:
                        ch = sys.stdin.read(1)
                        if ch.lower() == "q":
                            self._quit_requested = True
                            break
            finally:
                try:
                    termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
                except Exception:
                    pass

        target = win_reader if os.name == "nt" else posix_reader
        listener = threading.Thread(target=target, daemon=True)
        listener.start()
        self._stdin_listener = listener

    def get_screen_size(self):
        # User explicitly requested 504x792
        return self.target_width, self.target_height

    def get_current_screen_resolution_xrandr(self):
        """Get current screen resolution using xrandr (Linux/X11)."""
        try:
            result = subprocess.run(
                "xrandr | grep '\\*' | awk '{print $1}'",
                shell=True,
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if result.stdout.strip():
                res_str = result.stdout.strip().split("\n")[0]
                if "x" in res_str:
                    w, h = map(int, res_str.split("x")[0:2])
                    return (w, h)
        except Exception as e:
            self.system_logger.debug("Resolution check failed: %s", e)
        return None

    def wait_for_target_resolution(self, target_res, timeout=30, check_interval=0.5):
        """Wait for screen to reach target resolution before rendering."""
        start_time = time.time()
        while (time.time() - start_time) < timeout:
            current = self.get_current_screen_resolution()
            if current == target_res:
                time.sleep(1.0)  # stabilize
                return True
            time.sleep(check_interval)
        return False

    def _force_fullscreen_linux(self, window_title, delay=0.5):
        sys_name = platform.system().lower()
        if "linux" not in sys_name:
            return False
        
        # Wait for window to map
        time.sleep(delay)
        
        try:
            # 1. Remove decorations and force fullscreen property
            subprocess.run(
                ["wmctrl", "-r", window_title, "-b", "add,fullscreen"],
                capture_output=True, timeout=1.0
            )
            
            # 2. Nuclear option: Explicitly set geometry and style (helps if WM ignores fullscreen)
            # Remove maximization to allow resizing
            subprocess.run(
                ["wmctrl", "-r", window_title, "-b", "remove,maximized_vert,maximized_horz"],
                capture_output=True, timeout=1.0
            )
            # Force exact position and size
            subprocess.run(
                ["wmctrl", "-r", window_title, "-e", f"0,0,0,{self.target_width},{self.target_height}"],
                capture_output=True, timeout=1.0
            )
            # Keep on top
            subprocess.run(
                ["wmctrl", "-r", window_title, "-b", "add,above"],
                capture_output=True, timeout=1.0
            )
            return True
        except Exception as e:
            self.system_logger.warning(f"Fullscreen force failed: {e}")
        return False

    def fit_to_screen(self, image, screen_w, screen_h, background_color=(0, 0, 0), preserve_aspect=True):
        h, w = image.shape[:2]
        if not preserve_aspect:
            return cv2.resize(image, (screen_w, screen_h), interpolation=cv2.INTER_LINEAR)
        scale = min(screen_w / max(1, w), screen_h / max(1, h))
        new_w = max(1, int(w * scale))
        new_h = max(1, int(h * scale))
        resized = cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        canvas = np.zeros((screen_h, screen_w, 3), dtype=np.uint8)
        canvas[:] = background_color
        x = (screen_w - new_w) // 2
        y = (screen_h - new_h) // 2
        canvas[y:y + new_h, x:x + new_w] = resized
        return canvas

    def open_capture_with_retry(self, device_ids=None, attempts=None, delay=None):
        device_ids = device_ids or self.camera_device_order
        max_attempts = attempts if attempts is not None else self.max_camera_attempts
        delay = delay if delay is not None else self.camera_retry_delay
        last_error = None
        attempt = 0
        while True:
            attempt += 1
            for device_id in device_ids:
                label = self.camera_labels.get(device_id, f"Camera{device_id}")
                suffix = f"/{max_attempts}" if max_attempts is not None else ""
                self.system_logger.info(
                    "Camera probe %s (device %s) attempt %s%s",
                    label, device_id, attempt, suffix
                )
                cap = cv2.VideoCapture(device_id)
                if cap.isOpened():
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.target_width)
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.target_height)
                    self.width = self.target_width
                    self.height = self.target_height
                    self.system_logger.info(
                        "Camera %s opened at %sx%s",
                        label, self.width, self.height
                    )
                    return cap
                last_error = f"{label} (device {device_id}) not available"
                cap.release()
                self.system_logger.warning(
                    "Camera %s not found on attempt %s%s",
                    label, attempt, suffix
                )
            if max_attempts is not None and attempt >= max_attempts:
                break
            time.sleep(delay)
        raise RuntimeError(last_error or "No camera available")


    def record_event(self, event_type, person_id=None, active_two_hand=None):
        if not self.enable_stats_event_logging:
            return
        if active_two_hand is None:
            active_two_hand = self.count_active_two_hand_players()
        try:
            self.stats_logger.info(
                "Event: %s | Person: %s | Total: %s | Interacted: %s | Transfers: %s | Active2H: %s",
                event_type, person_id if person_id is not None else "N/A",
                len(self.players_seen), len(self.players_interacted),
                self.total_transfers, active_two_hand
            )
        except Exception as e:
            self.system_logger.error("Failed to record event: %s", e)

    def log_event(self, event_type, person_id=None, extra=None):
        info = {"event": event_type}
        if person_id is not None:
            info["person"] = person_id
        if extra:
            info.update(extra)
        self.timeline.append((time.time(), info))
        if not self.enable_stats_event_logging:
            return
        try:
            self.stats_logger.info("EVENT %s | person=%s | extra=%s", event_type, person_id, extra or {})
        except Exception:
            pass

    def register_new_person(self, now):
        person_id = self.player_id_counter
        self.player_id_counter += 1
        player = Player(person_id)
        self.tracked_players[person_id] = player
        person = PersonRecord(person_id, player)
        self.people[person_id] = person
        self.unique_people_count += 1
        self.players_seen.add(person_id)
        self.log_event("NEW_UNIQUE_PERSON", person_id)
        self.record_event("person_detected", person_id)
        return person_id

    def mark_person_visible(self, person_id, now, returned_score=None):
        person = self.people.get(person_id)
        if not person:
            return
        was_visible = person.visible
        person.start_visible(now)
        person.last_seen = now
        if not was_visible and person.last_exit_time is not None:
            person.returned_count += 1
            self.log_event("PERSON_RETURNED", person_id, {"score": returned_score})
        if person.visible:
            person.exit_logged = False

    def mark_person_hidden(self, person_id, now, event_type):
        person = self.people.get(person_id)
        if not person:
            return
        person.stop_visible(now)
        self.log_event(event_type, person_id)

    def compute_face_signature(self, detection, w, h):
        try:
            bbox = detection.location_data.relative_bounding_box
            keypoints = detection.location_data.relative_keypoints or []
            if not keypoints:
                return None
            vec = []
            bw = max(bbox.width, 1e-3)
            bh = max(bbox.height, 1e-3)
            for kp in keypoints:
                vx = (kp.x - bbox.xmin) / bw
                vy = (kp.y - bbox.ymin) / bh
                vec.extend([vx, vy])
            return np.array(vec, dtype=np.float32)
        except Exception:
            return None

    def cosine_similarity(self, a, b):
        if a is None or b is None:
            return 0.0
        denom = (np.linalg.norm(a) * np.linalg.norm(b))
        if denom < 1e-6:
            return 0.0
        return float(np.dot(a, b) / denom)

    def match_person_by_face(self, signature, now):
        best_id = None
        best_score = 0.0
        if signature is None:
            return None, 0.0
        for person_id, person in self.people.items():
            if now - person.last_seen > self.grace_long:
                continue
            score = self.cosine_similarity(signature, person.face_signature)
            if score > best_score:
                best_score = score
                best_id = person_id
        if best_id is not None and best_score >= self.face_similarity_threshold:
            return best_id, best_score
        return None, best_score

    def compute_body_signature(self, hand_positions):
        if len(hand_positions) < 1:
            return None
        xs = [p[0] for p in hand_positions]
        ys = [p[1] for p in hand_positions]
        span = 0.0
        if len(hand_positions) >= 2:
            span = math.hypot(xs[0] - xs[1], ys[0] - ys[1])
        avg_x = sum(xs) / len(xs)
        avg_y = sum(ys) / len(ys)
        return np.array([span, avg_x, avg_y], dtype=np.float32)

    def match_person_by_body(self, body_sig, now):
        if body_sig is None:
            return None
        best_id = None
        best_dist = float("inf")
        for person_id, person in self.people.items():
            if person.body_signature is None:
                continue
            if now - person.last_seen > self.grace_medium:
                continue
            dist = np.linalg.norm(body_sig - person.body_signature)
            if dist < best_dist:
                best_dist = dist
                best_id = person_id
        return best_id

    def detect_fist(self, hand_landmarks):
        wrist = hand_landmarks.landmark[0]
        finger_tips = [8, 12, 16, 20]
        finger_pips = [6, 10, 14, 18]
        fingers_folded = 0
        for tip_idx, pip_idx in zip(finger_tips, finger_pips):
            tip = hand_landmarks.landmark[tip_idx]
            pip = hand_landmarks.landmark[pip_idx]
            d_tip = math.hypot(tip.x - wrist.x, tip.y - wrist.y)
            d_pip = math.hypot(pip.x - wrist.x, pip.y - wrist.y)
            if d_tip < d_pip:
                fingers_folded += 1
        return fingers_folded >= 3

    def detect_open_palm(self, hand_landmarks):
        wrist = hand_landmarks.landmark[0]
        finger_tips = [8, 12, 16, 20]
        finger_pips = [6, 10, 14, 18]
        fingers_extended = 0
        for tip_idx, pip_idx in zip(finger_tips, finger_pips):
            tip = hand_landmarks.landmark[tip_idx]
            pip = hand_landmarks.landmark[pip_idx]
            d_tip = math.hypot(tip.x - wrist.x, tip.y - wrist.y)
            d_pip = math.hypot(pip.x - wrist.x, pip.y - wrist.y)
            if d_tip > d_pip:
                fingers_extended += 1
        return fingers_extended >= 3

    def match_hand_to_player(self, palm_pos, label):
        now = time.time()
        best_face_player = None
        min_face_distance = float("inf")
        for pid, data in self.face_centers.items():
            center, ts = data
            if now - ts > self.grace_medium:
                continue
            distance = math.hypot(palm_pos[0] - center[0], palm_pos[1] - center[1])
            if distance < self.face_match_threshold and distance < min_face_distance:
                min_face_distance = distance
                best_face_player = pid
        if best_face_player is not None and best_face_player in self.tracked_players:
            return best_face_player

        min_distance = float('inf')
        best_match_player = None
        for player_id, player in self.tracked_players.items():
            for hand_label, hand in player.hands.items():
                if hand.position and hand.is_active(timeout=self.hand_timeout):
                    distance = math.hypot(palm_pos[0] - hand.position[0],
                                          palm_pos[1] - hand.position[1])
                    threshold = self.hand_match_threshold if hand_label == label else self.person_span_threshold
                    if distance < threshold and distance < min_distance:
                        min_distance = distance
                        best_match_player = player_id

        if best_match_player is None and self.people:
            recent = sorted(self.people.values(), key=lambda p: p.last_seen, reverse=True)
            if recent and now - recent[0].last_seen <= self.grace_medium:
                best_match_player = recent[0].id

        if best_match_player is None:
            best_match_player = self.register_new_person(now)
        return best_match_player


    def update_faces(self, face_results, w, h):
        now = time.time()
        if not face_results.detections:
            return
        detections = face_results.detections
        for det in detections:
            bbox = det.location_data.relative_bounding_box
            face_width = int(bbox.width * w)
            face_height = int(bbox.height * h)
            face_size = min(face_width, face_height)
            if face_size < self.min_face_size:
                continue
            confidence = det.score[0] if det.score else 0
            if confidence < self.min_face_detection_confidence:
                continue
            cx = int((bbox.xmin + bbox.width * 0.5) * w)
            cy = int((bbox.ymin + bbox.height * 0.5) * h)
            center = (cx, cy)
            signature = self.compute_face_signature(det, w, h)
            matched_id, score = self.match_person_by_face(signature, now)
            if matched_id is None:
                matched_id = self.register_new_person(now)
            if matched_id not in self.tracked_players:
                self.tracked_players[matched_id] = Player(matched_id)
            person = self.people.get(matched_id)
            if person:
                person.player = self.tracked_players[matched_id]
                if signature is not None:
                    person.face_signature = signature
                person.last_seen = now
            self.mark_person_visible(matched_id, now, returned_score=score)
            self.tracked_faces[matched_id] = TrackedFace(matched_id, center, signature, matched_id)
            self.face_centers[matched_id] = (center, now)
        for face_id in list(self.tracked_faces.keys()):
            if not self.tracked_faces[face_id].is_active(self.face_timeout * 2):
                self.tracked_faces.pop(face_id, None)

    def count_active_two_hand_players(self):
        return sum(1 for p in self.tracked_players.values() if p.both_hands_active(timeout=self.hand_timeout))

    def log_active_two_hand_change(self):
        current = self.count_active_two_hand_players()
        if current != self.last_active_two_hand_count:
            self.last_active_two_hand_count = current
            self.record_event("active_people_change", active_two_hand=current)

    def count_active_faces(self):
        active_count = sum(1 for f in self.tracked_faces.values() if f.is_active(self.face_timeout))
        if active_count == 0:
            active_count = sum(1 for p in self.tracked_players.values() 
                             if p.any_hand_active(timeout=self.hand_timeout))
        return active_count

    def cleanup_people_visibility(self, now):
        currently_visible = 0
        for person_id, person in list(self.people.items()):
            delta = now - person.last_seen
            if person.visible and delta > self.grace_short:
                self.mark_person_hidden(person_id, now, "HANDS_HIDDEN")
            if delta > self.grace_medium and not person.exit_logged:
                person.exit_logged = True
                person.last_exit_time = now
                self.log_event("PERSON_EXIT", person_id)
            if delta > self.grace_long:
                self.tracked_players.pop(person_id, None)
                self.tracked_faces.pop(person_id, None)
                self.face_centers.pop(person_id, None)
            if person.visible:
                currently_visible += 1
        self.currently_visible = currently_visible

    def log_session_summary(self, error=None):
        if self.session_summary_logged:
            return
        self.session_summary_logged = True
        session_duration = (datetime.now() - self.session_start).total_seconds()
        self.stats_logger.info("=" * 70)
        self.stats_logger.info("SESSION SUMMARY")
        self.stats_logger.info("Duration: %.1f seconds", session_duration)
        self.stats_logger.info("Total people: %s", len(self.players_seen))
        self.stats_logger.info("Unique people: %s", self.unique_people_count)
        self.stats_logger.info("Interacted: %s", len(self.players_interacted))
        self.stats_logger.info("Transfers: %s", self.total_transfers)
        for person_id, person in self.people.items():
            self.stats_logger.info(
                "Person %s visible_time=%.1fs returns=%s",
                person_id, person.total_visible_time, person.returned_count
            )
        self.stats_logger.info("=" * 70)

    def update_two_hand_engagement(self, cube_center, require_open=True):
        engaged = False
        hold_candidate = False
        if cube_center and self.cube_owner_player_id is not None:
            owner_player = self.tracked_players.get(self.cube_owner_player_id)
            if owner_player:
                left_hand = owner_player.hands.get("Left")
                right_hand = owner_player.hands.get("Right")

                def hand_ready(hand):
                    if not hand or not hand.position:
                        return False
                    if not hand.is_active(timeout=self.hand_timeout):
                        return False
                    if require_open and not hand.is_open:
                        return False
                    dx = hand.position[0] - cube_center[0]
                    dy = hand.position[1] - cube_center[1]
                    return math.hypot(dx, dy) <= self.two_hand_distance_threshold

                engaged = hand_ready(left_hand) and hand_ready(right_hand)
                if engaged and left_hand and right_hand:
                    slow_left = left_hand.speed <= self.two_hand_hold_speed_threshold
                    slow_right = right_hand.speed <= self.two_hand_hold_speed_threshold
                    hold_candidate = slow_left and slow_right
        self.two_hand_fade_target = 1.0 if engaged else 0.0

        change = 0.18 if hold_candidate else -0.12
        self.two_hand_hold_confidence = max(0.0, min(1.0, self.two_hand_hold_confidence + change))
        now = time.time()
        if not self.two_hand_hold_intent and self.two_hand_hold_confidence >= self.two_hand_hold_activate_threshold:
            self.two_hand_hold_intent = True
            self.two_hand_hold_last_change = now
        elif self.two_hand_hold_intent:
            should_release = (
                self.two_hand_hold_confidence <= self.two_hand_hold_release_threshold and
                (now - self.two_hand_hold_last_change) > self.two_hand_hold_release_delay
            )
            if should_release:
                self.two_hand_hold_intent = False
                self.two_hand_hold_last_change = now



    def apply_two_hand_background(self, base_frame, segmented_frame, dt, cube_center=None):
        dt = max(0.0, min(dt, 0.2))
        if self.two_hand_fade_target > self.two_hand_fade_alpha:
            rate = 1.0 / max(self.two_hand_fade_in_duration, 1e-3)
            self.two_hand_fade_alpha = min(1.0, self.two_hand_fade_alpha + dt * rate)
        else:
            rate = 1.0 / max(self.two_hand_fade_out_duration, 1e-3)
            self.two_hand_fade_alpha = max(0.0, self.two_hand_fade_alpha - dt * rate)
        
        if self.two_hand_fade_alpha <= 0.0 or segmented_frame is None:
            return base_frame
        
        h, w = base_frame.shape[:2]
        if segmented_frame.shape[:2] != (h, w):
            segmented_frame = cv2.resize(segmented_frame, (w, h))
            
        # Determine center for the freeze effect
        cx, cy = cube_center if cube_center else (w // 2, h // 2)
        
        # Create coordinate grids
        y_indices, x_indices = np.indices((h, w))
        
        # Calculate approximate distance from center (using simpler Euclidean distance)
        # We can optimize this if needed, but for 504x792 it's fast enough
        dist_map = np.sqrt((x_indices - cx)**2 + (y_indices - cy)**2)
        
        # Find maximum distance to any corner to normalize
        corners = [(0,0), (w,0), (0,h), (w,h)]
        max_dist = max(math.hypot(c[0]-cx, c[1]-cy) for c in corners)
        
        # Normalize distance: 0 (at center) to 1 (at farthest corner)
        norm_dist = dist_map / max(1.0, max_dist)
        
        # Calculate threshold based on alpha
        # Alpha 0 -> Threshold 1.0 (only corners might barely show)
        # Alpha 1 -> Threshold 0.0 (everything shown)
        # We want "Frozen" part (background) to appear where dist > threshold
        
        # Invert logic: We reveal background starting from outside (dist=1) to inside (dist=0)
        # Current progress of freeze: 0.0 (none) -> 1.0 (full) mechanism is two_hand_fade_alpha
        
        # Let's say freeze_progress = self.two_hand_fade_alpha
        # safe_radius = (1.0 - freeze_progress) * max_dist
        # pixels with dist > safe_radius should be frozen
        
        # Add a bit of 'overdrive' to ensure center closes fully at alpha=1.0
        # effective_progress goes from 0.0 to 1.2
        effective_progress = self.two_hand_fade_alpha * 1.2
        
        # safe_zone_limit is the normalized distance below which is strictly safe (foreground)
        # As progress increases, limit decreases from 1.2 downto -0.2
        safe_zone_limit = 1.0 - effective_progress
        
        feather = max(0.05, float(self.freeze_wave_softness))
        
        # Mask calculation:
        # We want 1.0 (frozen) where norm_dist > safe_zone_limit
        # smoothstep transition
        
        # v = (norm_dist - safe_zone_limit) / feather
        v = (norm_dist - safe_zone_limit) / feather
        t = np.clip(v, 0.0, 1.0)
        
        # Smooth hermite interpolation
        mask_val = t * t * (3.0 - 2.0 * t)
        
        mask = mask_val[..., None].astype(np.float32)
        
        base_f = base_frame.astype(np.float32)
        seg_f = segmented_frame.astype(np.float32)
        
        # Blended: where mask is 1 -> seg_f (frozen bg), where mask is 0 -> base_f (camera)
        blended = seg_f * mask + base_f * (1.0 - mask)
        
        return blended.astype(np.uint8)

    # Removed draw_branding as requested


    def load_promo_overlay(self):
        promo_path = os.path.join(os.path.dirname(__file__), "01.png")
        try:
            overlay = cv2.imread(promo_path, cv2.IMREAD_UNCHANGED)
            if overlay is None:
                self.system_logger.warning("Could not load promo overlay: %s", promo_path)
                return None
            if overlay.shape[2] == 3:
                overlay = cv2.cvtColor(overlay, cv2.COLOR_BGR2BGRA)
            self.system_logger.info("Loaded promo overlay: %s", promo_path)
            return overlay
        except Exception as exc:
            self.system_logger.error("Failed to load promo overlay %s: %s", promo_path, exc)
            return None

    def load_banner_image(self, filename, auto_crop=False):
        banner_path = os.path.join(os.path.dirname(__file__), filename)
        try:
            img = cv2.imread(banner_path, cv2.IMREAD_UNCHANGED)
            if img is None:
                self.system_logger.warning("Could not load banner: %s", banner_path)
                return None
            if img.shape[2] == 3:
                img = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
            
            if auto_crop and img.shape[2] == 4:
                # Find non-transparent pixels to crop
                alpha = img[:, :, 3]
                pts = cv2.findNonZero(alpha)
                if pts is not None:
                    x, y, w, h = cv2.boundingRect(pts)
                    img = img[y:y+h, x:x+w]
                    self.system_logger.info("Auto-cropped %s to %dx%d", filename, w, h)
                
                # Fix "Black Borders" (Halos) during resizing: 
                # Bleed the colors into the transparent areas. 
                # We use dilation on the RGB channels while keeping alpha separate.
                mask = (img[:, :, 3] == 0)
                if np.any(mask):
                    rgb = img[:, :, :3]
                    # Dilate RGB to fill transparent edges with nearby colors
                    kernel = np.ones((5,5), np.uint8)
                    dilated_rgb = cv2.dilate(rgb, kernel, iterations=2)
                    # Re-apply alpha: keep only the dilated RGB where original was transparent
                    img[:, :, :3] = np.where(mask[:, :, None], dilated_rgb, rgb)

            self.system_logger.info("Loaded banner: %s", banner_path)
            return img
        except Exception as exc:
            self.system_logger.error("Failed to load banner %s: %s", banner_path, exc)
            return None


    def load_cube_texture(self):
        ice_path = os.path.join(os.path.dirname(__file__), "first.png")
        try:
            self.cube_texture = cv2.imread(ice_path, cv2.IMREAD_UNCHANGED)
            if self.cube_texture is not None:
                if self.cube_texture.shape[2] == 3:
                    self.cube_texture = cv2.cvtColor(self.cube_texture, cv2.COLOR_BGR2BGRA)
                
                # Remove green/gray background using chroma key
                # Convert to HSV for better color detection
                hsv = cv2.cvtColor(self.cube_texture[:, :, :3], cv2.COLOR_BGR2HSV)
                
                # Define range for green/gray background color
                # Adjust these values if needed for your specific image
                lower_green = np.array([35, 20, 80])   # Hue 35-85 for green shades
                upper_green = np.array([85, 255, 200])
                
                # Also detect grayish-green tones
                lower_gray = np.array([30, 10, 100])
                upper_gray = np.array([90, 80, 180])
                
                # Create masks for background colors
                mask_green = cv2.inRange(hsv, lower_green, upper_green)
                mask_gray = cv2.inRange(hsv, lower_gray, upper_gray)
                bg_mask = cv2.bitwise_or(mask_green, mask_gray)
                
                # Erode mask slightly to avoid affecting cube edges
                kernel = np.ones((3, 3), np.uint8)
                bg_mask = cv2.erode(bg_mask, kernel, iterations=1)
                
                # Apply mask: make background pixels transparent
                b, g, r, a = cv2.split(self.cube_texture)
                a = np.where(bg_mask > 0, 0, a)  # Set alpha to 0 where background
                self.cube_texture = cv2.merge((b, g, r, a.astype(np.uint8)))
                
                # Brighten the texture
                c_alpha = self.config.getfloat("Cube", "contrast_boost", fallback=1.2)
                c_beta = self.config.getint("Cube", "brightness_boost", fallback=30)
                
                # Increase brightness and contrast
                b, g, r, a = cv2.split(self.cube_texture)
                b = cv2.convertScaleAbs(b, alpha=c_alpha, beta=c_beta)
                g = cv2.convertScaleAbs(g, alpha=c_alpha, beta=c_beta)
                r = cv2.convertScaleAbs(r, alpha=c_alpha, beta=c_beta)
                self.cube_texture = cv2.merge((b, g, r, a))
                
                print(f"✅ Loaded cube texture with chroma key: {ice_path}")
            else:
                print(f"⚠️ Could not load {ice_path}")
        except Exception as e:
            print(f"⚠️ Could not load ice.png: {e}")
            self.cube_texture = None

    def draw_3d_cube(self, frame, center_x, center_y, size, rotation, owner_color):
        h, w = frame.shape[:2]
        half_size = size // 2
        vertices = np.array([
            [-half_size, -half_size, -half_size], [half_size, -half_size, -half_size],
            [half_size, half_size, -half_size], [-half_size, half_size, -half_size],
            [-half_size, -half_size, half_size], [half_size, -half_size, half_size],
            [half_size, half_size, half_size], [-half_size, half_size, half_size],
        ])
        cache_key = int(round(rotation)) % 360
        rot_matrix = self.rotation_cache.get(cache_key)
        if rot_matrix is None:
            angle_x = np.radians(cache_key)
            angle_y = np.radians(cache_key * 0.5)
            rot_x = np.array([[1, 0, 0], [0, np.cos(angle_x), -np.sin(angle_x)], [0, np.sin(angle_x), np.cos(angle_x)]])
            rot_y = np.array([[np.cos(angle_y), 0, np.sin(angle_y)], [0, 1, 0], [-np.sin(angle_y), 0, np.cos(angle_y)]])
            rot_matrix = np.dot(rot_x.T, rot_y.T)
            self.rotation_cache[cache_key] = rot_matrix
        rotated = np.dot(vertices, rot_matrix)
        projected = rotated[:, :2] + np.array([center_x, center_y])
        projected = projected.astype(int)
        cube_top_y = int(np.min(projected[:, 1])) if projected.size else center_y
        faces = [[0, 1, 2, 3], [4, 5, 6, 7], [0, 1, 5, 4], [2, 3, 7, 6], [0, 3, 7, 4], [1, 2, 6, 5]]
        face_depths = [(sum(rotated[i][2] for i in face), face) for face in faces]
        face_depths.sort(key=lambda x: x[0])
        cube_layer = np.zeros((h, w, 4), dtype=np.uint8)
        back_faces = [f for f in face_depths if f[0] < 0]
        front_faces = [f for f in face_depths if f[0] >= 0]
        def draw_faces(faces_list, dest_layer):
            for depth, face in faces_list:
                dst_pts = np.array([projected[i] for i in face], dtype=np.float32)
                if self.cube_texture is not None:
                    tex_h, tex_w = self.cube_texture.shape[:2]
                    src_pts = np.array([[0, 0], [tex_w, 0], [tex_w, tex_h], [0, tex_h]], dtype=np.float32)
                    M = cv2.getPerspectiveTransform(src_pts, dst_pts)
                    warped = cv2.warpPerspective(
                        self.cube_texture, M, (w, h),
                        flags=cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_CONSTANT,
                        borderValue=(0, 0, 0, 0)  # Transparent border
                    )
                    if warped.shape[2] == 3:
                        warped = cv2.cvtColor(warped, cv2.COLOR_BGR2BGRA)
                    
                    # Create face polygon mask
                    poly_mask = np.zeros((h, w), dtype=np.uint8)
                    cv2.fillPoly(poly_mask, [dst_pts.astype(np.int32)], 255)
                    
                    # Use TEXTURE's alpha channel combined with polygon mask
                    # Only show pixels that are: 1) inside polygon AND 2) have alpha > 0 in texture
                    texture_alpha = warped[:, :, 3].astype(np.float32)
                    
                    # Combine: polygon mask AND texture alpha
                    combined_alpha = (poly_mask.astype(np.float32) / 255.0) * (texture_alpha / 255.0)
                    
                    # Apply face opacity
                    face_alpha = getattr(self, 'cube_opacity', 255)
                    combined_alpha = combined_alpha * (face_alpha / 255.0)
                    
                    warped[:, :, 3] = (combined_alpha * 255).astype(np.uint8)
                    
                    x_r, y_r, w_r, h_r = cv2.boundingRect(dst_pts.astype(np.int32))
                    x_r = max(0, x_r); y_r = max(0, y_r)
                    w_r = min(w - x_r, w_r); h_r = min(h - y_r, h_r)
                    
                    if w_r > 0 and h_r > 0:
                        roi_dest = dest_layer[y_r:y_r+h_r, x_r:x_r+w_r]
                        roi_src = warped[y_r:y_r+h_r, x_r:x_r+w_r]
                        src_alpha = roi_src[:, :, 3] / 255.0
                        src_inv = 1.0 - src_alpha
                        for c in range(3):
                            roi_dest[:, :, c] = (src_alpha * roi_src[:, :, c] + src_inv * roi_dest[:, :, c])
                        roi_dest[:, :, 3] = np.maximum(roi_dest[:, :, 3], roi_src[:, :, 3])
                    
                    # No edge lines - cleaner look
                else:
                    pts = dst_pts.astype(np.int32).reshape((-1, 1, 2))
                    cv2.fillPoly(dest_layer, [pts], (255, 191, 0, 200))
        draw_faces(back_faces, cube_layer)
        cube_alpha = cube_layer[:, :, 3] / 255.0
        cube_inv = 1.0 - cube_alpha
        for c in range(3):
            frame[:, :, c] = (cube_alpha * cube_layer[:, :, c] + cube_inv * frame[:, :, c]).astype(np.uint8)
        return frame

    def run(self):
        self.system_logger.info("Multi-User Camera starting...")
        target_res = (self.target_width, self.target_height)
        self.system_logger.info("Ensuring target resolution %sx%s ...", *target_res)
        self.enforce_display_resolution = True
        self.fullscreen_enabled = self.ensure_target_resolution(target_res, timeout=30)
        
        if self.fullscreen_enabled:
            self.system_logger.info("Target resolution confirmed")
        else:
            self.system_logger.warning("Target resolution not available or check timed out")

        self.record_event("session_start")
        error = None
        screen_w, screen_h = self.get_screen_size()
        
        # Backend initialization
        use_tkinter = TKINTER_AVAILABLE and sys.platform.startswith('linux')
        use_pygame = False
        tk_root = None
        tk_label = None
        pygame_screen = None
        self._quit_requested = False
        self._start_stdin_listener()

        if use_tkinter:
            try:
                tk_root = tk.Tk()
                tk_root.title(self.window_name)
                # Force geometry immediately
                tk_root.geometry(f"{self.target_width}x{self.target_height}+0+0")
                # fullscreen=True is KEY
                tk_root.attributes('-fullscreen', True)
                tk_root.configure(background='black')
                # Try to remove decorations explicitly
                tk_root.overrideredirect(True)
                
                # Make label large
                tk_label = tk.Label(tk_root, bg='black', borderwidth=0)
                tk_label.pack(fill=tk.BOTH, expand=True)
                
                # Binds
                def request_quit(event=None):
                    self._quit_requested = True
                tk_root.bind('<q>', request_quit)
                tk_root.bind('<Escape>', request_quit)
                tk_root.bind_all('<q>', request_quit)
                tk_root.bind_all('<Escape>', request_quit)
                
                # Force update to apply changes
                try:
                    tk_root.focus_force()
                    tk_label.focus_set()
                except Exception:
                    pass
                tk_root.update()
                self.system_logger.info("Tkinter fullscreen initialized")
            except Exception as e:
                self.system_logger.error(f"Tkinter init failed: {e}")
                # Don't disable use_tkinter immediately, try one more config? 
                # No, if Tk fails, we must fallback.
                use_tkinter = False
                if tk_root:
                    try:
                        tk_root.destroy()
                    except:
                        pass
                tk_root = None

        if not use_tkinter and use_pygame:
            try:
                pygame.init()
                pygame.mouse.set_visible(False)
                pygame_screen = pygame.display.set_mode(
                    (self.target_width, self.target_height),
                    pygame.FULLSCREEN | pygame.NOFRAME | pygame.HWSURFACE | pygame.DOUBLEBUF
                )
                self.system_logger.info("PyGame fullscreen initialized")
            except Exception as e:
                self.system_logger.warning("PyGame init failed: %s", e)
                use_pygame = False
        
        if not use_tkinter and not use_pygame:
             cv2.namedWindow(self.window_name, cv2.WINDOW_NORMAL)

        fullscreen_applied = False
        try:
            while True:
                if self._quit_requested:
                    break

                ret, frame = self.cap.read()
                if not ret:
                    attempt_info = "retrying until success" if self.max_camera_attempts is None else f"up to {self.max_camera_attempts} attempts"
                    self.system_logger.warning(
                        "Camera frame read failed. Attempting to reinitialize (%s)",
                        attempt_info
                    )
                    try:
                        self.cap.release()
                    except Exception:
                        pass
                    try:
                        self.cap = self.open_capture_with_retry()
                        continue
                    except Exception as cam_err:
                        error = cam_err
                        self.system_logger.error("Failed to reinitialize camera: %s", cam_err)
                        break
                # Apply camera rotation from settings
                if CAMERA_ROTATION == 90:
                    frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
                elif CAMERA_ROTATION == 180:
                    frame = cv2.rotate(frame, cv2.ROTATE_180)
                elif CAMERA_ROTATION == 270:
                    frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
                
                # Apply horizontal mirror if enabled
                if CAMERA_MIRROR:
                    frame = cv2.flip(frame, 1)
                if frame.shape[1] != self.target_width or frame.shape[0] != self.target_height:
                    frame = cv2.resize(frame, (self.target_width, self.target_height))
                now = time.time()
                dt = now - self.last_frame_time
                self.last_frame_time = now
                h, w, _ = frame.shape
                base_frame = frame
                segmented_frame = self.background_remover.apply(base_frame)
                rgb_frame = cv2.cvtColor(base_frame, cv2.COLOR_BGR2RGB)
                if self._face_skip_counter == 0:
                    face_results = self.face_detector.process(rgb_frame)
                    self.update_faces(face_results, w, h)
                self._face_skip_counter = (self._face_skip_counter + 1) % max(1, self.face_detection_interval)
                for player in self.tracked_players.values():
                    for hand in player.hands.values():
                        hand.begin_frame()
                results = self.hands_detector.process(rgb_frame)
                if results.multi_hand_landmarks:
                    self.last_hand_time = time.time()
                    self.idle_mode = False
                elif time.time() - self.last_hand_time > 3.0:
                    self.idle_mode = True
                if results.multi_hand_landmarks:
                    handedness_list = results.multi_handedness or [None] * len(results.multi_hand_landmarks)
                    for hand_landmarks, handedness in zip(results.multi_hand_landmarks, handedness_list):
                        palm_x = int(hand_landmarks.landmark[9].x * w)
                        palm_y = int(hand_landmarks.landmark[9].y * h)
                        label = handedness.classification[0].label if handedness and handedness.classification else "Right"
                        is_fist = self.detect_fist(hand_landmarks)
                        is_open = self.detect_open_palm(hand_landmarks)
                        player_id = self.match_hand_to_player((palm_x, palm_y), label)
                        player = self.tracked_players[player_id]
                        hand = player.update_hand(label, (palm_x, palm_y), is_fist, is_open)
                        person = self.people.get(player_id)
                        if person:
                            person.last_seen = now
                            self.mark_person_visible(player_id, now)
                        if self.cube_owner_player_id is None:
                            hand.has_cube = True
                            self.cube_owner_player_id = player_id
                            self.cube_owner_hand_label = label
                            self.cube_visible = True
                            self.target_freeze = 100 if is_open else 10
                            self.players_interacted.add(player_id)
                            self.log_event("INTERACTION_START", player_id)
                for player in self.tracked_players.values():
                    for hand in player.hands.values():
                        hand.finalize_frame()
                for pid, person in self.people.items():
                    player_ref = self.tracked_players.get(pid)
                    if not player_ref:
                        continue
                    positions = [
                        h.position for h in player_ref.hands.values()
                        if h.position and h.is_active(timeout=self.hand_timeout)
                    ]
                    if positions:
                        body_sig = self.compute_body_signature(positions)
                        if body_sig is not None:
                            person.body_signature = body_sig
                owner_player = None
                owner_hand = None
                cube_center = None
                two_hand_midpoint = None
                cube_draw_pos = None
                reference_center = None
                midpoint_candidate = None
                two_hand_ready = False
                has_midpoint = False
                if self.cube_owner_player_id is not None:
                    owner_player = self.tracked_players.get(self.cube_owner_player_id)
                    owner_hand = None if not owner_player else (
                        owner_player.hands.get(self.cube_owner_hand_label) if self.cube_owner_hand_label
                        else owner_player.active_hand(self.hand_timeout)
                    )

                    # Define helpers early
                    def hand_active(hand):
                        return (hand and hand.position and 
                                hand.is_active(timeout=self.hand_timeout))

                    def open_ready(hand):
                        return (hand_active(hand) and hand.is_open)

                    if owner_player:
                         # Always check for two hands first
                        left_hand = owner_player.hands.get("Left")
                        right_hand = owner_player.hands.get("Right")
                        if hand_active(left_hand) and hand_active(right_hand):
                            midpoint_candidate = (
                                (left_hand.position[0] + right_hand.position[0]) // 2,
                                (left_hand.position[1] + right_hand.position[1]) // 2
                            )
                            has_midpoint = True
                            # Prioritize midpoint for everything if both hands are active
                            cube_center = midpoint_candidate
                            reference_center = midpoint_candidate
                            
                            # Strict check for starting the freeze engagement (needs open palms)
                            if open_ready(left_hand) and open_ready(right_hand):
                                hands_distance = math.hypot(
                                    left_hand.position[0] - right_hand.position[0],
                                    left_hand.position[1] - right_hand.position[1]
                                )
                                if hands_distance < self.two_hand_distance_threshold * 1.5:
                                    two_hand_ready = True
                                    two_hand_midpoint = midpoint_candidate

                # Fallback: If no midpoint found from owner, scan ALL players for two-hand gesture
                if not midpoint_candidate:
                     def hand_active(hand):
                        # Use permissive timeout (x3) to prevent flickering
                        return (hand and hand.position and 
                                hand.is_active(timeout=self.hand_timeout * 3.0))

                     for p in self.tracked_players.values():
                        lh = p.hands.get("Left")
                        rh = p.hands.get("Right")
                        if hand_active(lh) and hand_active(rh):
                             midpoint_candidate = (
                                (lh.position[0] + rh.position[0]) // 2,
                                (lh.position[1] + rh.position[1]) // 2
                             )
                             has_midpoint = True
                             # Auto-claim ownership if we found a strong candidate
                             if self.cube_owner_player_id is None:
                                 self.cube_owner_player_id = p.id
                                 # We don't necessarily set a hand label since it's a two-hand gesture
                             
                             # Found candidate, force visible
                             self.cube_visible = True

                             # Check ready state
                             if lh.is_open and rh.is_open:
                                 dist = math.hypot(lh.position[0]-rh.position[0], lh.position[1]-rh.position[1])
                                 if dist < self.two_hand_distance_threshold * 1.5:
                                     two_hand_ready = True
                                     two_hand_midpoint = midpoint_candidate
                             break # Found one, stop scanning

                if self.cube_owner_player_id is not None:
                    # ... previous owner_player logic ...
                    pass

                    if owner_hand and owner_hand.position and owner_hand.is_active(timeout=self.hand_timeout * 2):
                        self.target_freeze = 100 if owner_hand.is_open else 10
                        self.cube_visible = True
                        # Only override if we didn't find a midpoint
                        if not midpoint_candidate:
                            reference_center = owner_hand.position
                            cube_center = owner_hand.position
                    elif not self.freeze_locked and not midpoint_candidate:
                        self.cube_owner_player_id = None
                        self.cube_owner_hand_label = None
                        self.target_freeze = 0
                        self.cube_visible = False
                elif not self.freeze_locked:
                    self.target_freeze = 0
                    self.cube_visible = False

                if two_hand_ready or (midpoint_candidate is not None):
                    # We have two hands, use midpoint as the anchor for freeze logic and cube centering
                    target_mid = midpoint_candidate if midpoint_candidate else two_hand_midpoint
                    two_hand_midpoint = target_mid
                    self.two_hand_hold_center = target_mid
                    cube_center = target_mid
                    has_midpoint = True
                    # If we have midpoint, we are definitely interacting
                    self.cube_visible = True
                    # Only force target 100 if both hands are open, otherwise stay at hand default
                    if two_hand_ready:
                        self.target_freeze = 100
                else:
                    two_hand_midpoint = None
                    self.two_hand_hold_center = None
                    self.two_hand_hold_intent = False
                    self.two_hand_hold_confidence = 0.0
                # Use midpoint as detection center for freeze engagement if we have two hands
                detection_center = midpoint_candidate if midpoint_candidate is not None else reference_center
                if not two_hand_ready:
                    # If hands aren't open/ready, we don't force detection_center to None here,
                    # but we tell engagement logic it doesn't require open palms yet.
                    pass
                
                self.update_two_hand_engagement(detection_center, require_open=two_hand_ready)
                if two_hand_midpoint or midpoint_candidate:
                    target_mid = two_hand_midpoint if two_hand_midpoint else midpoint_candidate
                    offset = int(self.cube_size * 0.35)
                    cube_draw_pos = (
                        target_mid[0],
                        max(self.cube_size // 2, target_mid[1] - offset)
                    )
                elif cube_center:
                    cube_draw_pos = cube_center
                elif owner_hand and owner_hand.position:
                    cube_draw_pos = owner_hand.position
                elif owner_hand and owner_hand.prev_position:
                    cube_draw_pos = owner_hand.prev_position
                elif self.last_cube_anchor and (self.cube_visible or self.freeze_locked or has_midpoint):
                    cube_draw_pos = self.last_cube_anchor

                smoothed_cube_pos = self.smooth_cube_position(cube_draw_pos, dt)
                anchor_pos = smoothed_cube_pos or cube_draw_pos or self.last_cube_anchor or (w // 2, h // 2)
                if not self.freeze_locked and (smoothed_cube_pos or cube_draw_pos):
                    self.last_cube_anchor = anchor_pos

                qr_active = False
                if (self.two_hand_fade_alpha >= 0.99 and self.cube_visible and self.qr_ready
                        and not self.freeze_locked):
                    self.qr_show_until = now + self.qr_display_duration
                    self.qr_ready = False
                    self.freeze_locked = True
                    self.freeze_frame = segmented_frame.copy() if segmented_frame is not None else base_frame.copy()
                    self.freeze_anchor = anchor_pos
                    self.freeze_anim_start_pos = anchor_pos
                    self.freeze_anim_start_time = now
                    self.banner_animator.start_animation(now)
                if self.two_hand_fade_alpha < 0.3:
                    self.qr_ready = True
                if now < self.qr_show_until:
                    qr_active = True
                else:
                    qr_active = False
                    if self.qr_show_until > 0.0:
                        self.freeze_locked = False
                        self.freeze_anchor = None
                        self.cube_owner_player_id = None
                        self.cube_owner_hand_label = None
                        self.cube_visible = False
                        self.target_freeze = 0
                        self.cube_render_pos = None
                        self.banner_animator.stop_animation()
                        self.qr_show_until = 0.0

                if qr_active and segmented_frame is not None:
                    display_frame = segmented_frame.copy()
                else:
                    display_frame = self.apply_two_hand_background(base_frame.copy(), segmented_frame, dt, cube_center=anchor_pos)

                # Freeze effect logic removed as requested

                for element in self.elements:
                    element.update(frozen=False)
                    element.draw(display_frame, 0)
                # --- CUBE DRAWING LOGIC ---
                cube_drawn = False
                
                # Calculate animated anchor for freeze mode
                animated_anchor = self.freeze_anchor
                if self.freeze_locked and self.freeze_anim_start_pos is not None:
                    # Use configured animation duration
                    anim_duration = getattr(self, 'freeze_anim_duration', 0.8)
                    anim_t = min(1.0, (now - self.freeze_anim_start_time) / anim_duration)
                    # Ease out cubic
                    ease = 1.0 - math.pow(1.0 - anim_t, 3)
                    start_x, start_y = self.freeze_anim_start_pos
                    target_x, target_y = (w // 2, h // 2)
                    curr_x = int(start_x + (target_x - start_x) * ease)
                    curr_y = int(start_y + (target_y - start_y) * ease)
                    animated_anchor = (curr_x, curr_y)

                effective_anchor = animated_anchor if self.freeze_locked else anchor_pos
                effective_cube_visible = self.cube_visible or self.freeze_locked
                # 1. Owner Hand / Two-Hand Gesture
                if (not cube_drawn and effective_cube_visible and
                        (self.cube_owner_player_id is not None or self.freeze_locked or midpoint_candidate)):
                    # Prefer the midpoint or candidate during two-hand logic
                    # PRIORITIZE HAND CONTROL even if frozen
                    if midpoint_candidate:
                        draw_pos = smoothed_cube_pos or cube_draw_pos or midpoint_candidate
                    elif owner_hand and owner_hand.position and owner_player:
                        draw_pos = smoothed_cube_pos or cube_draw_pos or owner_hand.position
                    elif self.freeze_locked:
                        draw_pos = effective_anchor
                    else:
                        draw_pos = effective_anchor
                    
                    if draw_pos:
                        self.cube_rotation = 0  # Lock orientation so text stays on one face
                        draw_x, draw_y = draw_pos
                        display_frame = self.draw_3d_cube(
                            display_frame,
                            draw_x,
                            draw_y,
                            self.cube_size,
                            self.cube_rotation,
                            owner_player.color if owner_player else (255, 255, 255)
                        )
                        cube_drawn = True

                # 2. Idle / Fallback (Draw in center if nothing else drew it)
                if not cube_drawn:
                    # Idle Animation - Cube floats in center
                    self.cube_rotation = 0  # No rotation in idle to keep text fixed
                    self.cube_float_phase += 0.05
                    float_y = math.sin(self.cube_float_phase) * 20
                    
                    idle_center = (w // 2, h // 2 + int(float_y))
                    display_frame = self.draw_3d_cube(
                        display_frame,
                        idle_center[0],
                        idle_center[1],
                        self.cube_size,  # IDLE SIZE
                        self.cube_rotation,
                        (255, 255, 255)
                    )
                    if (not self.cube_visible or self.cube_owner_player_id is None) and not qr_active and not self.freeze_locked:
                        display_frame = self.draw_cube_caption(
                            display_frame, idle_center, self.cube_size
                        )
                    if not qr_active and not self.freeze_locked:
                        display_frame = self.draw_idle_badge(display_frame)
                # Synchronized animation progress for all components
                anim_prog = 1.0
                if self.freeze_locked:
                    anim_prog = self.banner_animator.update(now)
                
                # ALWAYS draw static logo at the bottom (visible on ALL stages)
                if self.static_logo is not None:
                    lh, lw = self.static_logo.shape[:2]
                    max_w = w
                    scale = max_w / max(1, lw)
                    nw, nh = max(1, int(lw * scale)), max(1, int(lh * scale))
                    logo = cv2.resize(self.static_logo, (nw, nh), interpolation=cv2.INTER_AREA)
                    display_frame = self.overlay_image(display_frame, logo, 0, h - nh)
                
                # Draw freeze banners (12.png top, 6.png bottom) with synchronized animation
                display_frame = self.draw_freeze_banners(display_frame, force=(qr_active or self.freeze_locked), animate=True, anim_progress=anim_prog)
                
                # Draw QR corner if active
                display_frame = self.draw_qr_corner(display_frame, qr_active or self.freeze_locked, animate=self.freeze_locked, anim_progress=anim_prog)
                
                self.log_active_two_hand_change()
                fullscreen_frame = self.fit_to_screen(
                    display_frame, screen_w, screen_h, preserve_aspect=False
                )
                
                if use_tkinter and tk_root and tk_label:
                    try:
                        # Convert BGR to RGB
                        rgb = cv2.cvtColor(fullscreen_frame, cv2.COLOR_BGR2RGB)
                        img = Image.fromarray(rgb)
                        imgtk = ImageTk.PhotoImage(image=img)
                        tk_label.configure(image=imgtk)
                        tk_label.image = imgtk
                        tk_root.update_idletasks()
                        tk_root.update()
                    except Exception as e:
                        self.system_logger.error(f"Tkinter update error: {e}")
                        break
                elif use_pygame and pygame_screen:
                    try:
                        # Pygame uses RGB, but check surfaces
                        rgb = cv2.cvtColor(fullscreen_frame, cv2.COLOR_BGR2RGB)
                        # Pygame surface from array. Transpose might be needed depending on implementation
                        # cv2: HxW, pygame: WxH. But make_surface expects column-major (W,H).
                        # Correct alignment:
                        frame_surf = pygame.surfarray.make_surface(np.swapaxes(rgb, 0, 1))
                        pygame_screen.blit(frame_surf, (0, 0))
                        pygame.display.update()
                        for event in pygame.event.get():
                            if event.type == pygame.QUIT:
                                self._quit_requested = True
                            elif event.type == pygame.KEYDOWN:
                                if event.key == pygame.K_q or event.key == pygame.K_ESCAPE:
                                    self._quit_requested = True
                    except Exception as e:
                        self.system_logger.error(f"Pygame update error: {e}")
                        break
                else:
                    cv2.imshow(self.window_name, fullscreen_frame)
                    if not fullscreen_applied:
                        try:
                            # 1. Standard OpenCV fullscreen property - DISABLED to allow manual stretch
                            # cv2.setWindowProperty(
                            #     self.window_name,
                            #     cv2.WND_PROP_FULLSCREEN,
                            #     cv2.WINDOW_FULLSCREEN,
                            # )
                            # 2. Manual Move: Aggressively offset to maintain aspect and hide all borders
                            # Shift up to hide title bar (-40)
                            # Increase height significantly (+80) to push bottom border off-screen
                            # USE screen_w/screen_h here, not internal target_width/height!
                            cv2.moveWindow(self.window_name, -10, -40)
                            cv2.resizeWindow(self.window_name, screen_w + 20, screen_h + 80)
                            
                            # 3. External tools (wmctrl) if available
                            if sys.platform.startswith("linux"):
                                self._force_fullscreen_linux(self.window_name)
                            fullscreen_applied = True
                        except cv2.error:
                            fullscreen_applied = True
                    key = cv2.waitKey(1) & 0xFF
                    if key == ord('q'):
                        break
        except KeyboardInterrupt:
            self.system_logger.info("Stopped by user")
        except Exception as e:
            error = e
            self.system_logger.error("Critical error: %s", e, exc_info=True)
        finally:
            self._quit_requested = True
            self.log_session_summary(error)
            self.cap.release()
            self.background_remover.close()
            cv2.destroyAllWindows()
            self.system_logger.info("System shutdown complete")

if __name__ == "__main__":
    app = Tele2FreezeEffect()
    app.run()
