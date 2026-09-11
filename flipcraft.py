#!/usr/bin/env python3
"""Capture a selected macOS screen region and package it as a PDF."""

from __future__ import annotations

import argparse
import ctypes
import importlib.util
import logging
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence


LOG = logging.getLogger("flipcraft")
MIN_PYTHON = (3, 10)
LOCALIZED_CHANGE_THRESHOLD = 0.08
CHANGED_PIXEL_RATIO_THRESHOLD = 0.03
PIXEL_NOISE_THRESHOLD = 8


class FlipcraftError(RuntimeError):
    """An expected, user-actionable pipeline failure."""


class UserCancelled(FlipcraftError):
    """The user cancelled ROI selection."""


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    width: int
    height: int

    def as_mss_monitor(self) -> dict[str, int]:
        return {"left": self.left, "top": self.top, "width": self.width, "height": self.height}


@dataclass(frozen=True)
class CaptureOptions:
    delay: float = 0.5
    max_pages: int = 1000
    same_page_count: int = 3
    diff_threshold: float = 0.0015
    total_pages: Optional[int] = None
    extra_pages: int = 10
    key_hold: float = 0.05
    turn_method: str = "right"


@dataclass(frozen=True)
class FrameMetrics:
    mean_difference: float
    changed_pixel_ratio: float
    changed_bbox_ratio: float


@dataclass(frozen=True)
class AppConfig:
    output: Path
    delay: float
    lang: str
    max_pages: int
    keep_images: bool
    skip_ocr: bool
    countdown: int
    same_page_count: int
    diff_threshold: float
    total_pages: Optional[int]
    extra_pages: int
    focus_click: bool
    key_hold: float
    turn_method: str
    retina_capture: bool
    force: bool


def normalize_rect(x1: int, y1: int, x2: int, y2: int) -> Rect:
    left, right = sorted((x1, x2))
    top, bottom = sorted((y1, y2))
    return Rect(left, top, right - left, bottom - top)


def clamp_rect(rect: Rect, bounds: Rect) -> Rect:
    left = max(rect.left, bounds.left)
    top = max(rect.top, bounds.top)
    right = min(rect.left + rect.width, bounds.left + bounds.width)
    bottom = min(rect.top + rect.height, bounds.top + bounds.height)
    if right <= left or bottom <= top:
        raise FlipcraftError("선택 영역이 캡처 가능한 화면 밖에 있습니다.")
    return Rect(left, top, right - left, bottom - top)


def logical_to_physical(selected: Rect, logical_desktop: Rect, physical_desktop: Rect) -> Rect:
    """Map Tk coordinates to the CoreGraphics coordinates expected by mss.

    Both APIs use global display coordinates. The union size of mixed-DPI
    monitors is not a Retina scale factor and must not be applied to the ROI.
    """
    del logical_desktop
    return clamp_rect(selected, physical_desktop)


def _framework_function(framework: str, symbol: str) -> Optional[Any]:
    path = f"/System/Library/Frameworks/{framework}.framework/{framework}"
    try:
        return getattr(ctypes.CDLL(path), symbol)
    except (OSError, AttributeError):
        return None


def macos_permission_status() -> tuple[Optional[bool], Optional[bool]]:
    """Return (screen_recording, accessibility), or None if an API is unavailable."""
    if platform.system() != "Darwin":
        return None, None
    screen_fn = _framework_function("CoreGraphics", "CGPreflightScreenCaptureAccess")
    accessibility_fn = _framework_function("ApplicationServices", "AXIsProcessTrusted")
    screen: Optional[bool] = None
    accessibility: Optional[bool] = None
    if screen_fn is not None:
        screen_fn.restype = ctypes.c_bool
        screen = bool(screen_fn())
    if accessibility_fn is not None:
        accessibility_fn.restype = ctypes.c_bool
        accessibility = bool(accessibility_fn())
    return screen, accessibility


def ensure_macos_permissions() -> None:
    screen, accessibility = macos_permission_status()
    missing: list[str] = []
    if screen is False:
        missing.append("화면 기록(Screen Recording)")
    if accessibility is False:
        missing.append("손쉬운 사용(Accessibility)")
    if missing:
        raise FlipcraftError(
            f"macOS 권한이 필요합니다: {', '.join(missing)}\n"
            "시스템 설정 > 개인정보 보호 및 보안에서 현재 터미널(또는 Python)을 "
            "허용한 뒤 터미널을 다시 실행해 주세요."
        )


def require_python() -> None:
    if sys.version_info < MIN_PYTHON:
        raise FlipcraftError(
            f"Python {'.'.join(map(str, MIN_PYTHON))} 이상이 필요합니다. "
            f"현재 버전: {platform.python_version()}"
        )


def require_python_modules() -> None:
    modules = {"mss": "mss", "PIL": "Pillow", "pynput": "pynput", "img2pdf": "img2pdf"}
    missing: list[str] = []
    for module, package in modules.items():
        if importlib.util.find_spec(module) is None:
            missing.append(package)
    if missing:
        raise FlipcraftError(
            "Python 패키지가 없습니다: " + ", ".join(missing)
            + "\n설치: python3 -m pip install -e ."
        )


def configure_mss_resolution(retina_capture: bool, darwin_module: Any = None) -> int:
    """Configure mss backing-pixel output without changing logical ROI coordinates."""
    if platform.system() != "Darwin":
        return 0
    if darwin_module is None:
        try:
            import mss.darwin as darwin_module
        except ImportError as exc:
            raise FlipcraftError(f"mss macOS 백엔드를 불러올 수 없습니다: {exc}") from exc
    if retina_capture:
        # mss.darwin documents IMAGE_OPTIONS=0 as enabling Retina scaling.
        darwin_module.IMAGE_OPTIONS = 0
    return int(darwin_module.IMAGE_OPTIONS)


def parse_ocr_languages(output: str) -> set[str]:
    return {
        value
        for line in output.splitlines()
        if (value := line.strip())
        and not value.lower().startswith("list of available languages")
    }


def ensure_external_dependencies(lang: str, skip_ocr: bool) -> None:
    if skip_ocr:
        return
    missing = [name for name in ("ocrmypdf", "tesseract", "gs") if not shutil.which(name)]
    if missing:
        raise FlipcraftError(
            "외부 프로그램이 없습니다: " + ", ".join(missing)
            + "\n설치: brew install tesseract tesseract-lang ghostscript ocrmypdf"
        )
    try:
        result = subprocess.run(
            ["tesseract", "--list-langs"], check=True, capture_output=True, text=True
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise FlipcraftError(f"Tesseract 언어 목록 확인 실패: {exc}") from exc
    installed = parse_ocr_languages(result.stdout + "\n" + result.stderr)
    unavailable = sorted(set(lang.split("+")) - installed)
    if unavailable:
        raise FlipcraftError(
            "Tesseract OCR 언어가 없습니다: " + ", ".join(unavailable)
            + "\n한국어가 필요하면: brew install tesseract-lang"
        )


class RoiSelector:
    """A translucent Tk overlay that returns a logical-coordinate rectangle."""

    def __init__(self) -> None:
        try:
            import tkinter as tk
        except ImportError as exc:
            raise FlipcraftError("Tkinter를 사용할 수 없습니다. Tk 지원 Python을 설치해 주세요.") from exc
        self.tk = tk
        try:
            self.root = tk.Tk()
        except Exception as exc:
            raise FlipcraftError(f"영역 선택 창을 열 수 없습니다: {exc}") from exc
        self.result: Optional[Rect] = None
        self.start_global: Optional[tuple[int, int]] = None
        self.start_local: Optional[tuple[int, int]] = None
        self.shape: Optional[int] = None
        self.root.withdraw()
        self.root.update_idletasks()
        self.logical_desktop = Rect(
            self.root.winfo_vrootx(), self.root.winfo_vrooty(),
            self.root.winfo_vrootwidth(), self.root.winfo_vrootheight()
        )
        geo = self.logical_desktop
        self.root.geometry(
            f"{geo.width}x{geo.height}{'+' if geo.left >= 0 else ''}{geo.left}"
            f"{'+' if geo.top >= 0 else ''}{geo.top}"
        )
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.30)
        except self.tk.TclError:
            pass
        self.canvas = tk.Canvas(self.root, bg="black", cursor="crosshair", highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.create_text(
            geo.width // 2, 36, text="캡처할 영역을 드래그하세요 · 취소: ESC",
            fill="white", font=("Helvetica", 18, "bold")
        )
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.root.bind("<Escape>", self._cancel)

    def _hide_overlay(self) -> None:
        """Stop intercepting input and flush the hide operation to WindowServer."""
        try:
            self.root.attributes("-topmost", False)
            self.canvas.unbind("<ButtonPress-1>")
            self.canvas.unbind("<B1-Motion>")
            self.canvas.unbind("<ButtonRelease-1>")
            self.root.unbind("<Escape>")
            self.root.withdraw()
            self.root.update_idletasks()
            self.root.update()
        except self.tk.TclError:
            pass

    def _press(self, event: Any) -> None:
        self.start_global = (event.x_root, event.y_root)
        self.start_local = (event.x, event.y)
        if self.shape is not None:
            self.canvas.delete(self.shape)
        self.shape = self.canvas.create_rectangle(
            event.x, event.y, event.x, event.y, outline="red", width=3
        )

    def _drag(self, event: Any) -> None:
        if self.start_local is None or self.shape is None:
            return
        self.canvas.coords(
            self.shape,
            self.start_local[0],
            self.start_local[1],
            event.x,
            event.y,
        )

    def _release(self, event: Any) -> None:
        if self.start_global is None:
            return
        selected = normalize_rect(
            self.start_global[0], self.start_global[1], event.x_root, event.y_root
        )
        if selected.width < 10 or selected.height < 10:
            return
        self.result = selected
        if self.shape is not None:
            self.canvas.delete(self.shape)
            self.shape = None
        self._hide_overlay()
        self.root.quit()

    def _cancel(self, _event: Any = None) -> None:
        self.result = None
        self._hide_overlay()
        self.root.quit()

    def select(self) -> tuple[Rect, Rect]:
        self.root.deiconify()
        self.root.focus_force()
        try:
            self.root.mainloop()
        finally:
            self._hide_overlay()
            self.root.destroy()
        if self.result is None:
            raise UserCancelled("영역 선택을 취소했습니다.")
        return self.result, self.logical_desktop


def select_physical_roi() -> Rect:
    try:
        import mss
    except ImportError as exc:
        raise FlipcraftError("mss가 설치되어 있지 않습니다.") from exc
    logical_roi, logical_desktop = RoiSelector().select()
    try:
        with mss.mss() as grabber:
            monitor = grabber.monitors[0]
    except Exception as exc:
        raise FlipcraftError(f"화면 정보를 읽지 못했습니다: {exc}") from exc
    physical_desktop = Rect(
        int(monitor["left"]), int(monitor["top"]),
        int(monitor["width"]), int(monitor["height"])
    )
    physical_roi = logical_to_physical(logical_roi, logical_desktop, physical_desktop)
    LOG.info(
        "선택 영역: logical=%s, capture=%s, desktop=%s",
        logical_roi,
        physical_roi,
        physical_desktop,
    )
    return physical_roi


def grab_image(grabber: Any, roi: Rect) -> Any:
    try:
        from PIL import Image
        shot = grabber.grab(roi.as_mss_monitor())
        return Image.frombytes("RGB", shot.size, shot.rgb)
    except Exception as exc:
        raise FlipcraftError(f"화면 캡처에 실패했습니다: {exc}") from exc


def frame_difference(first: Any, second: Any) -> float:
    """Return a normalized 0..1 mean grayscale difference."""
    return frame_metrics(first, second).mean_difference


def frame_metrics(first: Any, second: Any) -> FrameMetrics:
    """Measure global and localized visual differences between two frames."""
    if first.size != second.size:
        return FrameMetrics(1.0, 1.0, 1.0)
    from PIL import ImageChops, ImageStat

    left = first.convert("L").resize((256, 256))
    right = second.convert("L").resize((256, 256))
    difference = ImageChops.difference(left, right)
    histogram = difference.histogram()
    total_pixels = left.width * left.height
    changed_pixels = sum(histogram[PIXEL_NOISE_THRESHOLD + 1 :])
    bbox = difference.point(
        lambda value: 255 if value > PIXEL_NOISE_THRESHOLD else 0
    ).getbbox()
    if bbox is None:
        bbox_ratio = 0.0
    else:
        bbox_ratio = (
            (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]) / total_pixels
        )
    return FrameMetrics(
        mean_difference=float(ImageStat.Stat(difference).mean[0]) / 255.0,
        changed_pixel_ratio=changed_pixels / total_pixels,
        changed_bbox_ratio=bbox_ratio,
    )


def frames_are_same(first: Any, second: Any, mean_threshold: float) -> tuple[bool, FrameMetrics]:
    metrics = frame_metrics(first, second)
    same = (
        metrics.mean_difference <= mean_threshold
        or metrics.changed_bbox_ratio <= LOCALIZED_CHANGE_THRESHOLD
        or metrics.changed_pixel_ratio <= CHANGED_PIXEL_RATIO_THRESHOLD
    )
    return same, metrics


def capture_attempt_limit(options: CaptureOptions) -> int:
    if options.total_pages is not None:
        return options.total_pages + options.extra_pages
    return options.max_pages


def save_page(image: Any, directory: Path, page_number: int) -> Path:
    path = directory / f"page_{page_number:05d}.png"
    image.save(path, format="PNG")
    return path


def countdown(seconds: int, sleep: Callable[[float], None] = time.sleep) -> None:
    if seconds > 0:
        LOG.info("전자책 뷰어에 포커스를 맞춰 주세요.")
    for remaining in range(seconds, 0, -1):
        LOG.info("캡처 시작까지 %d초", remaining)
        sleep(1)


def focus_roi(
    roi: Rect,
    *,
    mouse: Any = None,
    left_button: Any = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Focus the window beneath the selected region with one center click."""
    if mouse is None:
        try:
            from pynput.mouse import Button, Controller
        except ImportError as exc:
            raise FlipcraftError(f"마우스 의존성이 없습니다: {exc.name}") from exc
        controller = Controller()
        button = Button.left
    else:
        controller = mouse
        button = left_button if left_button is not None else "left"
    point = (roi.left + roi.width // 2, roi.top + roi.height // 2)
    try:
        controller.position = point
        controller.click(button, 1)
    except Exception as exc:
        raise FlipcraftError(f"전자책 뷰어 포커스 클릭 실패: {exc}") from exc
    LOG.info("선택 영역 중앙을 클릭해 뷰어를 활성화했습니다: %s", point)
    sleep(0.25)


def frontmost_application_name() -> Optional[str]:
    identity = frontmost_application_identity()
    return identity[1] if identity is not None else None


def frontmost_application_identity() -> Optional[tuple[int, str]]:
    try:
        from AppKit import NSWorkspace

        application = NSWorkspace.sharedWorkspace().frontmostApplication()
        if application is None:
            return None
        return int(application.processIdentifier()), str(application.localizedName())
    except Exception:
        return None


def window_owner_at_point(
    windows: Sequence[dict[str, Any]],
    point: tuple[int, int],
    excluded_pid: int,
) -> Optional[tuple[int, str]]:
    """Return the frontmost normal window owner containing a screen point."""
    x, y = point
    for window in windows:
        pid = int(window.get("kCGWindowOwnerPID", 0))
        if not pid or pid == excluded_pid or int(window.get("kCGWindowLayer", 0)) != 0:
            continue
        bounds = window.get("kCGWindowBounds") or {}
        left = float(bounds.get("X", 0))
        top = float(bounds.get("Y", 0))
        width = float(bounds.get("Width", 0))
        height = float(bounds.get("Height", 0))
        if left <= x < left + width and top <= y < top + height:
            return pid, str(window.get("kCGWindowOwnerName", f"PID {pid}"))
    return None


def activate_application_at_roi(
    roi: Rect, *, sleep: Callable[[float], None] = time.sleep
) -> str:
    """Activate the frontmost application window beneath the ROI center."""
    try:
        import Quartz
        from AppKit import (
            NSApplicationActivateAllWindows,
            NSApplicationActivateIgnoringOtherApps,
            NSRunningApplication,
        )
    except ImportError as exc:
        raise FlipcraftError(f"macOS 앱 활성화 모듈이 없습니다: {exc.name}") from exc

    point = (roi.left + roi.width // 2, roi.top + roi.height // 2)
    options = (
        Quartz.kCGWindowListOptionOnScreenOnly
        | Quartz.kCGWindowListExcludeDesktopElements
    )
    try:
        windows = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID)
        owner = window_owner_at_point(windows or [], point, os.getpid())
        if owner is None:
            raise FlipcraftError(
                "선택 영역 아래의 앱 창을 찾지 못했습니다. 뷰어 창이 화면에 보이는지 확인해 주세요."
            )
        pid, name = owner
        application = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if application is None:
            raise FlipcraftError(f"대상 앱을 찾지 못했습니다: {name} (PID {pid})")
        activated = application.activateWithOptions_(
            NSApplicationActivateAllWindows | NSApplicationActivateIgnoringOtherApps
        )
        sleep(0.5)
    except FlipcraftError:
        raise
    except Exception as exc:
        raise FlipcraftError(f"전자책 뷰어 활성화 실패: {exc}") from exc

    active = frontmost_application_identity()
    active_pid = active[0] if active is not None else None
    active_name = active[1] if active is not None else None
    if not activated or (active_pid is not None and active_pid != pid):
        raise FlipcraftError(
            f"선택 영역의 앱을 활성화하지 못했습니다. 대상={name}, 현재={active_name or '알 수 없음'}"
        )
    LOG.info("전자책 뷰어 활성화 성공: %s (PID %d)", name, pid)
    return name


def click_turn_point(roi: Rect, method: str) -> tuple[int, int]:
    ratios = {
        "click-left": 0.10,
        "click-center": 0.50,
        "click-right": 0.90,
    }
    ratio = ratios[method]
    return (roi.left + round(roi.width * ratio), roi.top + roi.height // 2)


def preview_capture(roi: Rect) -> None:
    try:
        import mss
        with mss.mss() as grabber:
            image = grab_image(grabber, roi)
    except FlipcraftError:
        raise
    except Exception as exc:
        raise FlipcraftError(f"테스트 캡처에 실패했습니다: {exc}") from exc
    LOG.info(
        "테스트 캡처 성공: %dx%d px (backing scale %.2fx%.2f)",
        image.width,
        image.height,
        image.width / roi.width,
        image.height / roi.height,
    )


def capture_pages(
    roi: Rect,
    directory: Path,
    options: CaptureOptions,
    *,
    grabber_factory: Optional[Callable[[], Any]] = None,
    keyboard: Any = None,
    right_key: Any = None,
    page_mouse: Any = None,
    left_button: Any = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=False)
    if grabber_factory is None:
        try:
            import mss
        except ImportError as exc:
            raise FlipcraftError(f"캡처 의존성이 없습니다: {exc.name}") from exc
        factory = mss.mss
    else:
        factory = grabber_factory
    click_method = options.turn_method.startswith("click-")
    if click_method:
        if page_mouse is None:
            try:
                from pynput.mouse import Button, Controller as MouseController
            except ImportError as exc:
                raise FlipcraftError(f"마우스 의존성이 없습니다: {exc.name}") from exc
            turn_mouse = MouseController()
            turn_button = Button.left
        else:
            turn_mouse = page_mouse
            turn_button = left_button if left_button is not None else "left"
        controller = None
        key = None
    else:
        if keyboard is None:
            try:
                from pynput.keyboard import Controller, Key
            except ImportError as exc:
                raise FlipcraftError(f"키보드 의존성이 없습니다: {exc.name}") from exc
            controller = Controller()
            key_map = {
                "right": Key.right,
                "left": Key.left,
                "pagedown": Key.page_down,
                "space": Key.space,
            }
            key = key_map[options.turn_method]
        else:
            controller = keyboard
            key = right_key if right_key is not None else options.turn_method
    pages: list[Path] = []
    same_count = 0
    attempt_limit = capture_attempt_limit(options)
    fixed_count_mode = options.total_pages is not None
    attempts = 1
    try:
        with factory() as grabber:
            previous = grab_image(grabber, roi)
            pages.append(save_page(previous, directory, 1))
            LOG.info("페이지 1 캡처")
            while attempts < attempt_limit:
                try:
                    if click_method:
                        turn_mouse.position = click_turn_point(roi, options.turn_method)
                        turn_mouse.click(turn_button, 1)
                    else:
                        controller.press(key)
                        try:
                            sleep(options.key_hold)
                        finally:
                            controller.release(key)
                except Exception as exc:
                    raise FlipcraftError(f"페이지 넘김 입력 실패: {exc}") from exc
                sleep(options.delay)
                attempts += 1
                current = grab_image(grabber, roi)
                same, metrics = frames_are_same(
                    previous, current, options.diff_threshold
                )
                if same:
                    retry_delay = max(options.delay, 0.25)
                    LOG.debug("화면 변화 재확인까지 %.2f초 대기", retry_delay)
                    sleep(retry_delay)
                    confirmed = grab_image(grabber, roi)
                    confirmed_same, confirmed_metrics = frames_are_same(
                        previous, confirmed, options.diff_threshold
                    )
                    if not confirmed_same:
                        current = confirmed
                        same = False
                        metrics = confirmed_metrics
                if same:
                    same_count += 1
                    if fixed_count_mode:
                        LOG.info(
                            "동일 화면 건너뜀 (시도 %d/%d, 평균 차이 %.6f, "
                            "변화 픽셀 %.2f%%, 변화 영역 %.2f%%)",
                            attempts,
                            attempt_limit,
                            metrics.mean_difference,
                            metrics.changed_pixel_ratio * 100,
                            metrics.changed_bbox_ratio * 100,
                        )
                    else:
                        LOG.info(
                            "동일 페이지 감지 %d/%d "
                            "(시도 %d/%d, 평균 차이 %.6f, 변화 픽셀 %.2f%%, "
                            "변화 영역 %.2f%%)",
                            same_count,
                            options.same_page_count,
                            attempts,
                            attempt_limit,
                            metrics.mean_difference,
                            metrics.changed_pixel_ratio * 100,
                            metrics.changed_bbox_ratio * 100,
                        )
                    if not fixed_count_mode and same_count >= options.same_page_count:
                        LOG.info("마지막 페이지로 판단하여 캡처를 종료합니다.")
                        break
                    continue
                same_count = 0
                previous = current
                pages.append(save_page(current, directory, len(pages) + 1))
                LOG.info(
                    "페이지 %d 캡처 (시도 %d/%d, 평균 차이 %.6f, "
                    "변화 픽셀 %.2f%%, 변화 영역 %.2f%%)",
                    len(pages),
                    attempts,
                    attempt_limit,
                    metrics.mean_difference,
                    metrics.changed_pixel_ratio * 100,
                    metrics.changed_bbox_ratio * 100,
                )
            else:
                if fixed_count_mode:
                    LOG.info(
                        "고정 캡처 시도 %d회(전체 %d + 여유 %d)를 완료했습니다.",
                        attempt_limit,
                        options.total_pages,
                        options.extra_pages,
                    )
                else:
                    LOG.warning("최대 페이지 수(%d)에 도달했습니다.", options.max_pages)
    except KeyboardInterrupt:
        raise
    except FlipcraftError:
        raise
    except Exception as exc:
        raise FlipcraftError(f"캡처 루프가 중단되었습니다: {exc}") from exc
    return pages


def raw_pdf_bytes(image_paths: Sequence[Path]) -> bytes:
    if not image_paths:
        raise FlipcraftError("PDF로 만들 캡처 이미지가 없습니다.")
    try:
        import img2pdf
        return img2pdf.convert([str(path) for path in image_paths])
    except ImportError as exc:
        raise FlipcraftError("img2pdf가 설치되어 있지 않습니다.") from exc
    except Exception as exc:
        raise FlipcraftError(f"이미지 PDF 생성 실패: {exc}") from exc


def write_raw_pdf(image_paths: Sequence[Path], destination: Path) -> None:
    try:
        destination.write_bytes(raw_pdf_bytes(image_paths))
    except FlipcraftError:
        raise
    except OSError as exc:
        raise FlipcraftError(f"PDF 파일을 쓸 수 없습니다: {exc}") from exc


def ocr_command(raw_pdf: Path, output_pdf: Path, lang: str) -> list[str]:
    return [
        "ocrmypdf", "-l", lang, "--redo-ocr", "--output-type", "pdf",
        str(raw_pdf), str(output_pdf)
    ]


def run_ocr(raw_pdf: Path, output_pdf: Path, lang: str) -> None:
    LOG.info("OCR 처리 중: %s", lang)
    try:
        subprocess.run(ocr_command(raw_pdf, output_pdf, lang), check=True)
    except FileNotFoundError as exc:
        raise FlipcraftError("ocrmypdf를 찾을 수 없습니다.") from exc
    except subprocess.CalledProcessError as exc:
        raise FlipcraftError(f"OCR 처리 실패(종료 코드 {exc.returncode})") from exc


def package_pdf(
    images: Sequence[Path], output: Path, workspace: Path, lang: str, skip_ocr: bool
) -> None:
    raw_pdf = workspace / "temp_raw.pdf"
    staged_pdf = workspace / "final_output.pdf"
    LOG.info("%d개 이미지를 PDF로 병합합니다.", len(images))
    write_raw_pdf(images, raw_pdf)
    if skip_ocr:
        shutil.copyfile(raw_pdf, staged_pdf)
    else:
        run_ocr(raw_pdf, staged_pdf, lang)
    temporary_output: Optional[Path] = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{output.name}.", suffix=".tmp", dir=output.parent
        )
        os.close(descriptor)
        temporary_output = Path(temporary_name)
        shutil.copyfile(staged_pdf, temporary_output)
        os.replace(temporary_output, output)
    except OSError as exc:
        raise FlipcraftError(f"최종 PDF를 저장할 수 없습니다: {exc}") from exc
    finally:
        if temporary_output is not None:
            temporary_output.unlink(missing_ok=True)


def preserved_images_path(output: Path) -> Path:
    preferred = output.parent / f"{output.stem}_images"
    if not preferred.exists():
        return preferred
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return output.parent / f"{output.stem}_images_{timestamp}"


def ask_to_package(page_count: int) -> bool:
    if page_count <= 0 or not sys.stdin.isatty():
        return False
    while True:
        answer = input(
            f"\n캡처를 중단했습니다. {page_count}페이지로 PDF를 생성할까요? [Y/n] "
        ).strip().lower()
        if answer in ("", "y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flipcraft",
        description="선택한 화면 영역을 자동 캡처하여 검색 가능한 PDF로 만듭니다.",
    )
    parser.add_argument("output_path", nargs="?", help="최종 PDF 경로")
    parser.add_argument("-o", "--output", help="최종 PDF 경로 (기본: output.pdf)")
    parser.add_argument("-d", "--delay", type=float, default=0.5, help="페이지 렌더링 대기 시간")
    parser.add_argument("-l", "--lang", default="kor+eng", help="OCR 언어")
    parser.add_argument("-m", "--max-pages", type=int, default=1000, help="최대 캡처 페이지")
    parser.add_argument(
        "--total-pages", type=int,
        help="책의 전체 페이지 수; 지정하면 고정 횟수 모드 사용",
    )
    parser.add_argument(
        "--extra-pages", type=int, default=10,
        help="전체 페이지 수에 더할 여유 캡처 횟수",
    )
    parser.add_argument("--keep-images", action="store_true", help="원본 PNG 보관")
    parser.add_argument("--skip-ocr", action="store_true", help="OCR 생략")
    parser.add_argument(
        "--standard-resolution", action="store_false", dest="retina_capture",
        default=True, help="Retina backing-pixel 캡처 비활성화",
    )
    parser.add_argument("--countdown", type=int, default=3, help="포커스 대기 초")
    focus_group = parser.add_mutually_exclusive_group()
    focus_group.add_argument(
        "--focus-click", action="store_true", dest="focus_click", default=False,
        help="앱 활성화 후 선택 영역 중앙을 추가로 클릭",
    )
    focus_group.add_argument(
        "--no-focus-click", action="store_false", dest="focus_click",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--key-hold", type=float, default=0.05,
        help="페이지 넘김 키를 누르고 유지할 시간(초)",
    )
    parser.add_argument(
        "--turn-method",
        choices=(
            "right", "left", "pagedown", "space",
            "click-left", "click-center", "click-right",
        ),
        default="right",
        help="다음 페이지 입력 방식",
    )
    parser.add_argument("--same-page-count", type=int, default=3, help="종료 판정 연속 횟수")
    parser.add_argument(
        "--diff-threshold", type=float, default=0.0015,
        help="동일 페이지 차이 임계값(0~1)"
    )
    parser.add_argument("--force", action="store_true", help="기존 출력 PDF 덮어쓰기")
    parser.add_argument("-v", "--verbose", action="store_true", help="상세 로그")
    return parser


def config_from_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> AppConfig:
    if args.output and args.output_path and Path(args.output) != Path(args.output_path):
        parser.error("출력 경로는 위치 인자와 --output 중 하나만 지정하세요.")
    output = Path(args.output or args.output_path or "output.pdf").expanduser().resolve()
    if output.suffix.lower() != ".pdf":
        parser.error("출력 파일 확장자는 .pdf여야 합니다.")
    if args.delay < 0:
        parser.error("--delay는 0 이상이어야 합니다.")
    if args.max_pages < 1:
        parser.error("--max-pages는 1 이상이어야 합니다.")
    if args.total_pages is not None and args.total_pages < 1:
        parser.error("--total-pages는 1 이상이어야 합니다.")
    if args.extra_pages < 0:
        parser.error("--extra-pages는 0 이상이어야 합니다.")
    if args.countdown < 0:
        parser.error("--countdown은 0 이상이어야 합니다.")
    if args.key_hold < 0:
        parser.error("--key-hold는 0 이상이어야 합니다.")
    if args.same_page_count < 1:
        parser.error("--same-page-count는 1 이상이어야 합니다.")
    if not 0 <= args.diff_threshold <= 1:
        parser.error("--diff-threshold는 0과 1 사이여야 합니다.")
    if not args.lang.strip():
        parser.error("--lang은 비워둘 수 없습니다.")
    return AppConfig(
        output=output, delay=args.delay, lang=args.lang.strip(), max_pages=args.max_pages,
        keep_images=args.keep_images, skip_ocr=args.skip_ocr, countdown=args.countdown,
        same_page_count=args.same_page_count, diff_threshold=args.diff_threshold,
        total_pages=args.total_pages, extra_pages=args.extra_pages,
        focus_click=args.focus_click, key_hold=args.key_hold,
        turn_method=args.turn_method,
        retina_capture=args.retina_capture,
        force=args.force,
    )


def run(config: AppConfig) -> int:
    if platform.system() != "Darwin":
        raise FlipcraftError("flipcraft는 현재 macOS만 지원합니다.")
    if config.output.exists() and not config.force:
        raise FlipcraftError(
            f"출력 파일이 이미 존재합니다: {config.output}\n덮어쓰려면 --force를 사용하세요."
        )
    config.output.parent.mkdir(parents=True, exist_ok=True)
    ensure_macos_permissions()
    require_python_modules()
    ensure_external_dependencies(config.lang, config.skip_ocr)
    image_options = configure_mss_resolution(config.retina_capture)
    LOG.info(
        "캡처 해상도 모드: %s (mss IMAGE_OPTIONS=%d)",
        "Retina" if config.retina_capture else "표준",
        image_options,
    )
    roi = select_physical_roi()
    preview_capture(roi)
    countdown(config.countdown)
    click_turn_mode = config.turn_method.startswith("click-")
    activate_application_at_roi(roi)
    if config.focus_click and not click_turn_mode:
        # A real activation is performed first. This optional click helps apps
        # that require their document view, rather than just the app, focused.
        focus_roi(roi)
    if click_turn_mode:
        LOG.info(
            "좌표 클릭 페이지 넘김 모드: %s (대상 앱 활성화 완료)",
            config.turn_method,
        )

    workspace = Path(tempfile.mkdtemp(prefix="flipcraft-"))
    image_dir = workspace / "images"
    completed = False
    keep_workspace = False
    try:
        options = CaptureOptions(
            delay=config.delay, max_pages=config.max_pages,
            same_page_count=config.same_page_count, diff_threshold=config.diff_threshold,
            total_pages=config.total_pages, extra_pages=config.extra_pages,
            key_hold=config.key_hold,
            turn_method=config.turn_method,
        )
        try:
            images = capture_pages(roi, image_dir, options)
        except KeyboardInterrupt:
            images = sorted(image_dir.glob("page_*.png")) if image_dir.exists() else []
            if not ask_to_package(len(images)):
                keep_workspace = True
                LOG.warning("캡처 파일을 보존했습니다: %s", workspace)
                return 130
        package_pdf(images, config.output, workspace, config.lang, config.skip_ocr)
        if config.keep_images and image_dir.exists():
            destination = preserved_images_path(config.output)
            shutil.move(str(image_dir), destination)
            LOG.info("원본 이미지를 보관했습니다: %s", destination)
        completed = True
        LOG.info("완료: %s (%d페이지)", config.output, len(images))
        return 0
    except KeyboardInterrupt:
        keep_workspace = True
        LOG.warning("작업을 중단했습니다. 작업 파일: %s", workspace)
        return 130
    except Exception:
        keep_workspace = True
        raise
    finally:
        if completed and not keep_workspace:
            shutil.rmtree(workspace, ignore_errors=True)
        elif keep_workspace:
            LOG.warning("복구용 작업 디렉터리: %s", workspace)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )
    try:
        require_python()
        return run(config_from_args(args, parser))
    except UserCancelled as exc:
        LOG.info("%s", exc)
        return 130
    except FlipcraftError as exc:
        LOG.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        LOG.warning("사용자가 작업을 중단했습니다.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
