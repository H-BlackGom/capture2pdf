from pathlib import Path

import pytest

import flipcraft


def test_normalize_rect_supports_reverse_drag():
    assert flipcraft.normalize_rect(30, 50, 10, 20) == flipcraft.Rect(10, 20, 20, 30)


def test_logical_to_physical_retina_and_origin():
    logical = flipcraft.Rect(-100, 0, 1000, 500)
    physical = flipcraft.Rect(-200, 0, 2000, 1000)
    selected = flipcraft.Rect(0, 50, 100, 150)
    assert flipcraft.logical_to_physical(selected, logical, physical) == flipcraft.Rect(
        0, 50, 100, 150
    )


def test_logical_to_physical_clamps_to_desktop():
    logical = flipcraft.Rect(0, 0, 100, 100)
    physical = flipcraft.Rect(0, 0, 200, 200)
    selected = flipcraft.Rect(90, 90, 20, 20)
    assert flipcraft.logical_to_physical(selected, logical, physical) == flipcraft.Rect(
        90, 90, 20, 20
    )


def test_parse_ocr_languages():
    output = "List of available languages in /tmp (3):\neng\nkor\nosd\n"
    assert flipcraft.parse_ocr_languages(output) == {"eng", "kor", "osd"}


def test_ocr_command_has_no_shell_string(tmp_path):
    command = flipcraft.ocr_command(
        tmp_path / "raw file.pdf", tmp_path / "out file.pdf", "kor+eng"
    )
    assert command == [
        "ocrmypdf", "-l", "kor+eng", "--redo-ocr", "--output-type", "pdf",
        str(tmp_path / "raw file.pdf"), str(tmp_path / "out file.pdf")
    ]


def test_config_accepts_positional_output(tmp_path):
    parser = flipcraft.build_parser()
    args = parser.parse_args([str(tmp_path / "book.pdf"), "--skip-ocr"])
    config = flipcraft.config_from_args(args, parser)
    assert config.output == (tmp_path / "book.pdf").resolve()
    assert config.skip_ocr is True
    assert config.focus_click is False
    assert config.retina_capture is True


def test_config_enables_optional_focus_click(tmp_path):
    parser = flipcraft.build_parser()
    args = parser.parse_args([str(tmp_path / "book.pdf"), "--focus-click"])
    config = flipcraft.config_from_args(args, parser)
    assert config.focus_click is True


def test_config_can_disable_retina_capture(tmp_path):
    parser = flipcraft.build_parser()
    args = parser.parse_args([str(tmp_path / "book.pdf"), "--standard-resolution"])
    config = flipcraft.config_from_args(args, parser)
    assert config.retina_capture is False


def test_configure_mss_resolution_enables_backing_pixel_scaling(monkeypatch):
    class DarwinModule:
        IMAGE_OPTIONS = 19

    monkeypatch.setattr(flipcraft.platform, "system", lambda: "Darwin")
    module = DarwinModule()
    assert flipcraft.configure_mss_resolution(True, module) == 0
    assert module.IMAGE_OPTIONS == 0


def test_configure_mss_resolution_keeps_standard_options(monkeypatch):
    class DarwinModule:
        IMAGE_OPTIONS = 19

    monkeypatch.setattr(flipcraft.platform, "system", lambda: "Darwin")
    module = DarwinModule()
    assert flipcraft.configure_mss_resolution(False, module) == 19


@pytest.mark.parametrize(
    "arguments",
    [
        ["out.txt"],
        ["out.pdf", "--delay", "-1"],
        ["out.pdf", "--max-pages", "0"],
        ["out.pdf", "--total-pages", "0"],
        ["out.pdf", "--extra-pages", "-1"],
        ["out.pdf", "--diff-threshold", "1.1"],
    ],
)
def test_config_rejects_invalid_arguments(arguments):
    parser = flipcraft.build_parser()
    args = parser.parse_args(arguments)
    with pytest.raises(SystemExit):
        flipcraft.config_from_args(args, parser)


def test_preserved_images_path_avoids_existing_directory(tmp_path):
    output = tmp_path / "book.pdf"
    (tmp_path / "book_images").mkdir()
    result = flipcraft.preserved_images_path(output)
    assert result.parent == tmp_path
    assert result.name.startswith("book_images_")


def test_countdown_calls_sleep_for_each_second():
    calls = []
    flipcraft.countdown(3, sleep=calls.append)
    assert calls == [1, 1, 1]


def test_frame_difference_identical_and_changed():
    image_module = pytest.importorskip("PIL.Image")
    first = image_module.new("RGB", (20, 20), "white")
    same = image_module.new("RGB", (20, 20), "white")
    changed = image_module.new("RGB", (20, 20), "black")
    assert flipcraft.frame_difference(first, same) == 0.0
    assert flipcraft.frame_difference(first, changed) == 1.0


def test_localized_change_is_treated_as_same_page():
    image_module = pytest.importorskip("PIL.Image")
    first = image_module.new("RGB", (500, 500), "white")
    second = first.copy()
    second.paste("black", (0, 0, 100, 100))
    same, metrics = flipcraft.frames_are_same(first, second, 0.0015)
    assert metrics.mean_difference > 0.0015
    assert metrics.changed_bbox_ratio < flipcraft.LOCALIZED_CHANGE_THRESHOLD
    assert same is True


def test_page_wide_change_is_not_treated_as_same_page():
    image_module = pytest.importorskip("PIL.Image")
    first = image_module.new("RGB", (500, 500), "white")
    second = image_module.new("RGB", (500, 500), "black")
    same, metrics = flipcraft.frames_are_same(first, second, 0.0015)
    assert metrics.changed_bbox_ratio == 1.0
    assert same is False


def test_sparse_distributed_changes_are_treated_as_same_page():
    image_module = pytest.importorskip("PIL.Image")
    first = image_module.new("RGB", (500, 500), "white")
    second = first.copy()
    for position in range(0, 500, 50):
        second.paste("black", (position, position, position + 10, position + 10))
    same, metrics = flipcraft.frames_are_same(first, second, 0.0015)
    assert metrics.changed_bbox_ratio > flipcraft.LOCALIZED_CHANGE_THRESHOLD
    assert metrics.changed_pixel_ratio < flipcraft.CHANGED_PIXEL_RATIO_THRESHOLD
    assert same is True


def test_roi_rectangle_uses_canvas_local_coordinates():
    class Canvas:
        def __init__(self):
            self.drawn = None
            self.moved = None

        def create_rectangle(self, *coords, **_kwargs):
            self.drawn = coords
            return 1

        def delete(self, _shape):
            pass

        def coords(self, _shape, *coords):
            self.moved = coords

    class Event:
        def __init__(self, x, y, x_root, y_root):
            self.x = x
            self.y = y
            self.x_root = x_root
            self.y_root = y_root

    selector = flipcraft.RoiSelector.__new__(flipcraft.RoiSelector)
    selector.canvas = Canvas()
    selector.shape = None
    selector.start_global = None
    selector.start_local = None
    selector._press(Event(10, 20, 1010, 2020))
    selector._drag(Event(50, 70, 1050, 2070))
    assert selector.canvas.drawn == (10, 20, 10, 20)
    assert selector.canvas.moved == (10, 20, 50, 70)


def test_focus_roi_clicks_center_and_waits():
    class Mouse:
        def __init__(self):
            self.position = None
            self.clicks = []

        def click(self, button, count):
            self.clicks.append((button, count))

    mouse = Mouse()
    waits = []
    flipcraft.focus_roi(
        flipcraft.Rect(100, 200, 400, 600),
        mouse=mouse,
        left_button="left",
        sleep=waits.append,
    )
    assert mouse.position == (300, 500)
    assert mouse.clicks == [("left", 1)]
    assert waits == [0.25]


def test_click_turn_points():
    roi = flipcraft.Rect(100, 200, 1000, 600)
    assert flipcraft.click_turn_point(roi, "click-right") == (1000, 500)
    assert flipcraft.click_turn_point(roi, "click-center") == (600, 500)
    assert flipcraft.click_turn_point(roi, "click-left") == (200, 500)


def test_window_owner_at_point_chooses_frontmost_matching_window():
    windows = [
        {
            "kCGWindowOwnerPID": 10,
            "kCGWindowOwnerName": "Python",
            "kCGWindowLayer": 0,
            "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1000, "Height": 1000},
        },
        {
            "kCGWindowOwnerPID": 20,
            "kCGWindowOwnerName": "Aladin eBook",
            "kCGWindowLayer": 0,
            "kCGWindowBounds": {"X": 100, "Y": 100, "Width": 500, "Height": 700},
        },
    ]
    assert flipcraft.window_owner_at_point(windows, (300, 400), excluded_pid=10) == (
        20,
        "Aladin eBook",
    )


def test_capture_loop_saves_unique_pages_and_stops_after_duplicates(tmp_path):
    image_module = pytest.importorskip("PIL.Image")
    frames = iter(
        [
            image_module.new("RGB", (20, 20), "white"),
            image_module.new("RGB", (20, 20), "black"),
            image_module.new("RGB", (20, 20), "black"),
            image_module.new("RGB", (20, 20), "black"),
            image_module.new("RGB", (20, 20), "black"),
            image_module.new("RGB", (20, 20), "black"),
            image_module.new("RGB", (20, 20), "black"),
            image_module.new("RGB", (20, 20), "black"),
        ]
    )

    class Grabber:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class Keyboard:
        def __init__(self):
            self.events = []

        def press(self, key):
            self.events.append(("press", key))

        def release(self, key):
            self.events.append(("release", key))

    keyboard = Keyboard()
    original_grab_image = flipcraft.grab_image
    flipcraft.grab_image = lambda _grabber, _roi: next(frames)
    try:
        pages = flipcraft.capture_pages(
            flipcraft.Rect(0, 0, 20, 20),
            tmp_path / "images",
            flipcraft.CaptureOptions(
                delay=0, max_pages=20, same_page_count=3, diff_threshold=0
            ),
            grabber_factory=Grabber,
            keyboard=keyboard,
            right_key="right",
            sleep=lambda _seconds: None,
        )
    finally:
        flipcraft.grab_image = original_grab_image

    assert [path.name for path in pages] == ["page_00001.png", "page_00002.png"]
    assert len(keyboard.events) == 8


def test_fixed_count_mode_runs_total_plus_extra_and_keeps_only_unique(tmp_path):
    image_module = pytest.importorskip("PIL.Image")
    frames = iter([image_module.new("RGB", (20, 20), "white") for _ in range(9)])

    class Grabber:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class Keyboard:
        def __init__(self):
            self.events = []

        def press(self, key):
            self.events.append(("press", key))

        def release(self, key):
            self.events.append(("release", key))

    keyboard = Keyboard()
    original_grab_image = flipcraft.grab_image
    flipcraft.grab_image = lambda _grabber, _roi: next(frames)
    try:
        pages = flipcraft.capture_pages(
            flipcraft.Rect(0, 0, 20, 20),
            tmp_path / "fixed-images",
            flipcraft.CaptureOptions(
                delay=0, total_pages=3, extra_pages=2, same_page_count=1
            ),
            grabber_factory=Grabber,
            keyboard=keyboard,
            right_key="right",
            sleep=lambda _seconds: None,
        )
    finally:
        flipcraft.grab_image = original_grab_image

    assert len(pages) == 1
    assert len(keyboard.events) == 8


def test_click_turn_method_uses_right_side_of_roi(tmp_path):
    image_module = pytest.importorskip("PIL.Image")
    frames = iter([image_module.new("RGB", (20, 20), "white") for _ in range(3)])

    class Grabber:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class Mouse:
        def __init__(self):
            self.position = None
            self.clicks = []

        def click(self, button, count):
            self.clicks.append((button, count))

    mouse = Mouse()
    original_grab_image = flipcraft.grab_image
    flipcraft.grab_image = lambda _grabber, _roi: next(frames)
    try:
        flipcraft.capture_pages(
            flipcraft.Rect(100, 200, 1000, 600),
            tmp_path / "click-images",
            flipcraft.CaptureOptions(
                delay=0, total_pages=2, extra_pages=0, turn_method="click-right"
            ),
            grabber_factory=Grabber,
            page_mouse=mouse,
            left_button="left",
            sleep=lambda _seconds: None,
        )
    finally:
        flipcraft.grab_image = original_grab_image

    assert mouse.position == (1000, 500)
    assert mouse.clicks == [("left", 1)]


def test_capture_attempt_limit():
    assert flipcraft.capture_attempt_limit(
        flipcraft.CaptureOptions(max_pages=100)
    ) == 100
    assert flipcraft.capture_attempt_limit(
        flipcraft.CaptureOptions(total_pages=250, extra_pages=10)
    ) == 260


def test_package_pdf_stages_output_in_destination_directory(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    destination_dir = tmp_path / "destination"
    workspace.mkdir()
    destination_dir.mkdir()
    output = destination_dir / "book.pdf"

    def fake_write(_images, raw_pdf):
        raw_pdf.write_bytes(b"raw-pdf")

    monkeypatch.setattr(flipcraft, "write_raw_pdf", fake_write)
    flipcraft.package_pdf(
        [Path("page.png")], output, workspace, "eng", skip_ocr=True
    )
    assert output.read_bytes() == b"raw-pdf"
    assert not list(destination_dir.glob("*.tmp"))


def test_main_reports_old_python_before_platform_check(monkeypatch):
    monkeypatch.setattr(flipcraft.sys, "version_info", (3, 9, 0))
    assert flipcraft.main(["--skip-ocr"]) == 2
