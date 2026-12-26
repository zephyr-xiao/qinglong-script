"""验证码算法离线单测：不联网、不启动浏览器。

运行环境需要 cv2/numpy（青龙容器内已具备）：
    python3 test_captcha.py
"""
import json
import math
import os
import sys
import tempfile
import time
import types

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _install_playwright_stub():
    """离线单测环境可能没装 playwright/ddddocr，注入最小 stub 让模块能导入。

    captcha.py 与 main.py 顶层都 import playwright，缺依赖会在 import 阶段直接失败。
    这里只补齐导入所需的名字，不参与任何实际逻辑。

    仅在真实依赖确实缺失时注入：已安装 playwright 的环境不应被假模块遮蔽，
    否则将来想测真实依赖的用例会拿到 stub。
    """
    import importlib.util

    class _Dummy:
        def __init__(self, *args, **kwargs):
            pass

    class _StubTimeoutError(Exception):
        """模拟 playwright.sync_api.TimeoutError。"""

    def _stub(name, attrs=None):
        module = types.ModuleType(name)
        for attr, value in (attrs or {}).items():
            setattr(module, attr, value)
        sys.modules.setdefault(name, module)

    # ddddocr 与 playwright 独立判断：装了 playwright 但没装 ddddocr 的环境
    # （全新开发机常见）同样需要 ddddocr stub，不能被前面的提前 return 跳过
    if importlib.util.find_spec("ddddocr") is None:
        _stub("ddddocr", {"DdddOcr": _Dummy})

    if importlib.util.find_spec("playwright") is not None:
        return
    _stub("playwright")
    _stub("playwright.sync_api", {
        "TimeoutError": _StubTimeoutError,
        "sync_playwright": _Dummy,
    })


_install_playwright_stub()
import captcha


class FakeCtx:
    def __init__(self, temp_dir, config=None, det=None):
        self.temp_dir = temp_dir
        self.config = config or {"captcha_upscale_fallback": True, "captcha_debug": False}
        self.det = det

    def temp_path(self, name):
        return os.path.join(self.temp_dir, name)


def make_icon(seed, size=60):
    """生成带纹理的合成图标，保证 SIFT/ORB 有足够关键点。"""
    rng = np.random.default_rng(seed)
    img = np.full((size, size, 3), 255, np.uint8)
    for _ in range(8):
        pts = rng.integers(4, size - 4, size=(3, 2)).astype(np.int32)
        color = tuple(int(c) for c in rng.integers(0, 255, size=3))
        cv2.fillPoly(img, [pts], color)
    noise = rng.integers(0, 80, size=img.shape, dtype=np.uint8)
    return cv2.addWeighted(img, 0.85, noise, 0.15, 0)


def test_assignment():
    # 三个碎片各自的最优都是 0 号框（旧贪心必然撞车），全局分配存在唯一解
    sim = [
        [0.90, 0.85, 0.10],
        [0.88, 0.20, 0.15],
        [0.86, 0.30, 0.70],
    ]
    greedy = [max(range(3), key=lambda j: row[j]) for row in sim]
    assert greedy == [0, 0, 0], greedy

    assignment, total = captcha.assign_sprites(sim)
    assert assignment == (1, 0, 2), assignment
    assert len(set(assignment)) == 3
    assert abs(total - 2.43) < 1e-9, total

    boxes = [(0, 0, 10, 10), (20, 20, 30, 30), (40, 40, 50, 50)]
    assert captcha.validate_assignment(sim, assignment, boxes, 0.4)
    assert not captcha.validate_assignment(sim, assignment, boxes, 0.9)


def test_assignment_prefers_all_passing():
    # 总分最高的 (1,2,0) 含一条 0.10 的边；阈值优先应选全部达标的 (1,3,2)
    sim = [
        [0.41, 0.90, 0.00, 0.00],
        [0.00, 0.00, 0.90, 0.42],
        [0.10, 0.00, 0.41, 0.00],
    ]
    best_total, _ = captcha.assign_sprites(sim)
    assert best_total == (1, 2, 0), best_total

    assignment, _ = captcha.assign_sprites(sim, threshold=0.4)
    assert assignment == (1, 3, 2), assignment
    assert all(sim[i][assignment[i]] >= 0.4 for i in range(3))


class FakeDetector:
    """按调用顺序返回指定关键点数量的假检测器，用于验证低关键点保护。"""

    def __init__(self, counts):
        self.counts = list(counts)
        self.calls = 0

    def detectAndCompute(self, image, mask):
        count = self.counts[min(self.calls, len(self.counts) - 1)]
        self.calls += 1
        if count == 0:
            return [], None
        base = np.arange(8, dtype=np.float32)
        rows = [base + i * 100 for i in range(count)]
        return [object()] * count, np.vstack(rows)


def test_low_keypoint_guard(tmp):
    # 旧实现要求关键点 >=4；这里覆盖 3 vs 3 与 1 vs 3 两种简单图标场景
    original_sift = cv2.SIFT_create
    original_orb = cv2.ORB_create
    try:
        cv2.ORB_create = lambda: FakeDetector([0])

        path1 = os.path.join(tmp, "low1.png")
        path2 = os.path.join(tmp, "low2.png")
        cv2.imwrite(path1, np.zeros((20, 20), np.uint8))
        cv2.imwrite(path2, np.zeros((20, 20), np.uint8))

        for counts in ([3, 3], [1, 3]):
            cv2.SIFT_create = lambda counts=counts: FakeDetector(counts)
            similarity, _ = captcha.compute_similarity(path1, path2)
            assert similarity > 0.4, (counts, similarity)
    finally:
        cv2.SIFT_create = original_sift
        cv2.ORB_create = original_orb


def test_similarity(tmp):
    icon_a = make_icon(1)
    icon_b = make_icon(2)
    path_a = os.path.join(tmp, "icon_a.png")
    path_b = os.path.join(tmp, "icon_b.png")
    cv2.imwrite(path_a, icon_a)
    cv2.imwrite(path_b, icon_b)

    rng = np.random.default_rng(3)
    background = rng.integers(40, 200, size=(120, 120, 3), dtype=np.uint8)
    background[30:90, 30:90] = icon_a
    background_path = os.path.join(tmp, "bg.png")
    cv2.imwrite(background_path, background)

    sim_a, _ = captcha.compute_similarity(path_a, background_path)
    sim_b, _ = captcha.compute_similarity(path_b, background_path)
    assert sim_a > 0.4, sim_a
    assert sim_a > sim_b + 0.1, (sim_a, sim_b)


def test_quality_check(tmp):
    sprite = np.hstack([make_icon(10), make_icon(11), make_icon(12)])
    cv2.imwrite(os.path.join(tmp, "sprite.jpg"), sprite)
    rng = np.random.default_rng(4)
    cv2.imwrite(
        os.path.join(tmp, "captcha.jpg"),
        rng.integers(0, 255, size=(240, 320, 3), dtype=np.uint8),
    )
    ctx = FakeCtx(tmp)
    assert captcha.check_captcha(ctx), "正常碎片被误判"

    cv2.imwrite(os.path.join(tmp, "sprite.jpg"), np.full((60, 180, 3), 255, np.uint8))
    assert not captcha.check_captcha(ctx), "空白碎片未被拦截"

    broken = np.hstack([make_icon(13), make_icon(14), np.full((60, 60, 3), 255, np.uint8)])
    cv2.imwrite(os.path.join(tmp, "sprite.jpg"), broken)
    assert not captcha.check_captcha(ctx), "残缺碎片未被拦截"


class FakeDet:
    def __init__(self):
        self.calls = 0

    def detection(self, image_bytes):
        self.calls += 1
        if self.calls == 1:
            return [[10, 10, 50, 50], [60, 60, 100, 100]]
        return [[15, 15, 75, 75], [90, 90, 150, 150], [180, 180, 240, 240]]


def test_upscale_fallback(tmp):
    rng = np.random.default_rng(5)
    cv2.imwrite(
        os.path.join(tmp, "captcha.jpg"),
        rng.integers(0, 255, size=(200, 200, 3), dtype=np.uint8),
    )

    detector = FakeDet()
    ctx = FakeCtx(tmp, {"captcha_upscale_fallback": True, "captcha_debug": False}, detector)
    boxes = captcha.detect_candidates(ctx)
    assert detector.calls == 2, detector.calls
    assert len(boxes) == 3, boxes
    assert (120, 120, 160, 160) in boxes, boxes

    detector2 = FakeDet()
    ctx2 = FakeCtx(tmp, {"captcha_upscale_fallback": False, "captcha_debug": False}, detector2)
    assert captcha.detect_candidates(ctx2) == [(10, 10, 50, 50), (60, 60, 100, 100)]


def test_helpers():
    assert len(captcha._dedupe_boxes([(0, 0, 10, 10), (1, 1, 11, 11)])) == 1

    url = "https://turing.captcha.qcloud.com/x?img_index=1&image=abc123&sess=SECRET&tkid=9"
    brief = captcha._brief_url(url)
    assert "SECRET" not in brief and "sess" not in brief
    assert "img_index=1" in brief and "image=abc123" in brief

    data_uri = "data:image/png;base64," + "A" * 500
    assert "base64" not in captcha._brief_url(data_uri)

    reason = captcha._sanitize_reason(RuntimeError("HTTP 403 https://x/y?sess=SECRET"))
    assert "SECRET" not in reason and "<url>" in reason

    assert captcha._image_has_content(
        np.random.default_rng(6).integers(0, 255, size=(60, 60), dtype=np.uint8)
    )
    assert not captcha._image_has_content(np.zeros((60, 60), np.uint8))


def test_candidate_merge():
    candidates = [
        {"box": (10, 10, 100, 100), "scores": {}},
        {"box": (20, 20, 60, 60), "scores": {}},
    ]
    captcha._drop_contained(candidates)
    assert len(candidates) == 1, candidates
    assert candidates[0]["box"] == (10, 10, 100, 100)

    candidates = [{"box": (10, 10, 100, 100), "scores": {}}]
    captcha._add_candidate(candidates, (12, 12, 98, 98), 0, 0.8)
    assert len(candidates) == 1
    assert candidates[0]["scores"][0] == 0.8


def _paste(background, icon, x, y, scale=1.0):
    height, width = icon.shape[:2]
    resized = cv2.resize(icon, (int(width * scale), int(height * scale)))
    background[y:y + resized.shape[0], x:x + resized.shape[1]] = resized
    return (x, y, x + resized.shape[1], y + resized.shape[0])


def _textured_background(seed, size=(480, 672)):
    rng = np.random.default_rng(seed)
    background = np.zeros((size[0], size[1], 3), np.uint8)
    background[:] = (40, 55, 70)
    for _ in range(30):
        x, y = int(rng.integers(0, size[1] - 80)), int(rng.integers(0, size[0] - 80))
        w, h = int(rng.integers(40, 160)), int(rng.integers(40, 160))
        color = tuple(int(c) for c in rng.integers(20, 160, size=3))
        cv2.rectangle(background, (x, y), (x + w, y + h), color, -1)
    return background


def test_sift_localize(tmp):
    icons = [make_icon(30), make_icon(31), make_icon(32)]
    background = _textured_background(33)
    positions = [(80, 80, 1.0), (300, 200, 1.2), (500, 350, 0.9)]
    for icon, (x, y, scale) in zip(icons, positions):
        _paste(background, icon, x, y, scale)

    gray = cv2.cvtColor(background, cv2.COLOR_BGR2GRAY)
    for icon, (x, y, scale) in zip(icons, positions):
        template = cv2.cvtColor(icon, cv2.COLOR_BGR2GRAY)
        result = captcha.sift_localize(gray, template)
        assert result is not None, (x, y, scale)
        expected_x = x + icon.shape[1] * scale / 2
        expected_y = y + icon.shape[0] * scale / 2
        assert abs(result["center"][0] - expected_x) < 45, result
        assert abs(result["center"][1] - expected_y) < 45, result
        assert result["score"] > 0.3, result


def test_hybrid_recovery(tmp):
    icons = [make_icon(40), make_icon(41), make_icon(42)]
    background = _textured_background(43)
    positions = [(80, 80), (300, 200), (500, 350)]
    boxes = [_paste(background, icon, x, y) for icon, (x, y) in zip(icons, positions)]

    # 只给前两个图标检测框，第三个模拟 ddddocr 漏检
    det_boxes = boxes[:2]
    templates = [cv2.cvtColor(icon, cv2.COLOR_BGR2GRAY) for icon in icons]
    candidates = captcha.build_candidates(
        background,
        det_boxes,
        templates,
        {"captcha_sift_localize": True, "captcha_template_fallback": False},
    )
    assert len(candidates) >= 3, candidates

    crop_paths = []
    for idx, candidate in enumerate(candidates):
        crop = captcha._crop_box(background, candidate["box"])
        path = os.path.join(tmp, f"hybrid_{idx}.jpg")
        cv2.imwrite(path, crop)
        crop_paths.append(path)

    matrix = []
    for index in range(3):
        template_path = os.path.join(tmp, f"hybrid_tpl_{index}.jpg")
        cv2.imwrite(template_path, templates[index])
        row = []
        for cand_idx, crop_path in enumerate(crop_paths):
            base = captcha.compute_similarity(template_path, crop_path)[0]
            bonus = candidates[cand_idx]["scores"].get(index, 0.0)
            row.append(max(base, bonus))
        matrix.append(row)

    assignment, _ = captcha.assign_sprites(matrix, 0.4)
    assert assignment is not None
    assert all(matrix[i][assignment[i]] >= 0.4 for i in range(3)), (assignment, matrix)


def test_template_localize(tmp):
    icon = make_icon(50)
    background = _textured_background(51)
    # 按 1.5 倍粘贴，验证多尺度搜索
    box = _paste(background, icon, 200, 150, scale=1.5)
    gray = cv2.cvtColor(background, cv2.COLOR_BGR2GRAY)
    template = cv2.cvtColor(icon, cv2.COLOR_BGR2GRAY)
    result = captcha.template_localize(gray, template)
    assert result is not None, "模板匹配未找到图标"
    x1, y1, x2, y2 = result["box"]
    center = ((x1 + x2) // 2, (y1 + y2) // 2)
    expected = ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
    assert abs(center[0] - expected[0]) < 30, (center, expected)
    assert abs(center[1] - expected[1]) < 30, (center, expected)
    assert result["score"] > 0.6, result


def test_debug_dump(tmp):
    ctx = FakeCtx(tmp, {"captcha_debug": True, "captcha_debug_keep": 2, "similarity_threshold": 0.4})
    rng = np.random.default_rng(7)
    cv2.imwrite(os.path.join(tmp, "captcha.jpg"), rng.integers(0, 255, size=(120, 160, 3), dtype=np.uint8))
    cv2.imwrite(os.path.join(tmp, "sprite.jpg"), np.hstack([make_icon(20), make_icon(21), make_icon(22)]))

    # 指向临时目录，绝不能碰生产环境的 captcha_debug/
    debug_root = os.path.join(tmp, "captcha_debug")
    original_debug_dir = captcha._debug_dir
    captcha._debug_dir = lambda: debug_root
    try:
        for _ in range(3):
            captcha.dump_captcha_debug(
                ctx, "test-reason", boxes=[(10, 10, 40, 40)], assignment=(0,), sim_matrix=[[0.5]]
            )
            time.sleep(1.1)

        directories = sorted(os.listdir(debug_root))
        assert len(directories) == 2, directories
        latest = os.path.join(debug_root, directories[-1])
        assert os.path.exists(os.path.join(latest, "annotated.jpg"))
        assert os.path.exists(os.path.join(latest, "meta.json"))

        # keep=0 应归一化为 1，不能把刚写的目录也删掉
        captcha._prune_debug_dirs(0)
        assert len(os.listdir(debug_root)) == 1
    finally:
        captcha._debug_dir = original_debug_dir


def _load_main_module():
    """导入 main.py 用于纯函数测试（依赖 stub 已由模块顶部注入）。"""
    import main
    return main


def test_chromium_version_pick():
    """Chromium 目录必须按版本号数字排序取最新，不能被字典序骗到旧版。

    字典序下 "chromium-998" > "chromium-1248"，Playwright 升级后旧目录不删，
    按字符串排序会静默选到旧版浏览器。
    """
    import browser as browser_layer

    original_candidates = browser_layer.CHROMIUM_BINARY_CANDIDATES
    try:
        with tempfile.TemporaryDirectory(prefix="pw-ver-") as base:
            # 造两个版本目录，只有 998 和 1248；必须选 1248
            for version in ("998", "1248"):
                exe_dir = os.path.join(base, f"chromium-{version}", "chrome-linux64")
                os.makedirs(exe_dir, exist_ok=True)
                exe = os.path.join(exe_dir, "chrome")
                with open(exe, "w", encoding="utf-8") as f:
                    f.write("#!/bin/sh\n")
                os.chmod(exe, 0o755)

            browser_layer.CHROMIUM_BINARY_CANDIDATES = [base]
            picked = browser_layer._detect_playwright_chromium()
            assert picked, "未找到任何 Chromium"
            assert "chromium-1248" in picked, f"选错了版本: {picked}"
    finally:
        browser_layer.CHROMIUM_BINARY_CANDIDATES = original_candidates


def test_classify_sign_state():
    """签到状态文案归一：已完成/去签到/未知三态判定。"""
    main = _load_main_module()

    # 卡片 badge 已完成
    assert main.classify_sign_state(badge_text="每日签到 已完成 积分或抽奖券") == main.SIGN_STATE_DONE
    # 模态框标题「今日已签到」
    assert main.classify_sign_state(modal_title="今日已签到") == main.SIGN_STATE_DONE
    # 状态行「已领取 500 积分，明天再来」
    assert main.classify_sign_state(status_text="已领取 500 积分，明天再来") == main.SIGN_STATE_DONE
    # 可领取：卡片 badge 去签到
    assert main.classify_sign_state(badge_text="每日签到 去签到 积分或抽奖券") == main.SIGN_STATE_CLAIMABLE
    # 可领取：模态框标题选择今日奖励
    assert main.classify_sign_state(modal_title="选择今日奖励") == main.SIGN_STATE_CLAIMABLE
    # 未知文案（页面改版时的兜底，不能误判为可领取）
    assert main.classify_sign_state(badge_text="积分或抽奖券") == main.SIGN_STATE_UNKNOWN
    assert main.classify_sign_state() == main.SIGN_STATE_UNKNOWN
    # 多来源合并：任一出现已完成文案即 done
    assert main.classify_sign_state(badge_text="去签到", status_text="已领取 500 积分") == main.SIGN_STATE_DONE
    # 近似反例：「今日可领取」「未领取」都含「领取」字样，不能被误判成 done
    assert main.classify_sign_state(status_text="今日可领取") == main.SIGN_STATE_UNKNOWN
    assert main.classify_sign_state(status_text="未领取") == main.SIGN_STATE_UNKNOWN
    # 未绑定手机号/微信：卡片 badge、弹窗标题、状态行三种文案都要识别
    assert main.classify_sign_state(
        badge_text="每日签到 需绑定 积分或抽奖券"
    ) == main.SIGN_STATE_BINDING_REQUIRED
    assert main.classify_sign_state(modal_title="签到前需完成绑定") == main.SIGN_STATE_BINDING_REQUIRED
    assert main.classify_sign_state(
        status_text="签到前请先绑定手机号和微信"
    ) == main.SIGN_STATE_BINDING_REQUIRED
    # 普通「绑定」说明文案不能被误判成前置条件
    assert main.classify_sign_state(badge_text="绑定微信可得 2000 积分") == main.SIGN_STATE_UNKNOWN


class FakeLocator:
    """模拟 Playwright Locator 的最小接口，供被测函数使用。"""

    def __init__(self, text="", children=None, count=1, raises=False,
                 visible=False, wait_error=None, click_error=None):
        self._text = text
        self._children = children or {}
        self._count = count
        self._raises = raises
        self._visible = visible
        self._wait_error = wait_error
        self._click_error = click_error
        self.clicked = 0
        self.visible_calls = 0
        self.wait_state = None

    @property
    def first(self):
        return self

    def count(self):
        if self._raises:
            raise RuntimeError("locator dead")
        return self._count

    def nth(self, index):
        return self

    def locator(self, selector):
        if self._raises:
            raise RuntimeError("locator dead")
        if selector in self._children:
            return self._children[selector]
        raise LookupError(f"no child for {selector}")

    def inner_text(self, timeout=None):
        if self._raises:
            raise RuntimeError("locator dead")
        return self._text

    def wait_for(self, state=None, timeout=None):
        self.wait_state = state
        if self._wait_error:
            raise self._wait_error
        return None

    def is_visible(self):
        self.visible_calls += 1
        if self._raises:
            raise RuntimeError("locator dead")
        return self._visible

    def click(self, timeout=None, force=False):
        if self._click_error:
            raise self._click_error
        if self._raises:
            raise RuntimeError("locator dead")
        self.clicked += 1


class FakePage:
    """按选择器返回预置 locator，模拟签到弹窗的 DOM。"""

    def __init__(self, elements=None, raises=False):
        self._elements = elements or {}
        self._raises = raises

    def locator(self, selector):
        if self._raises:
            raise RuntimeError("page dead")
        if selector in self._elements:
            return self._elements[selector]
        # 未预置的选择器视为不存在（count 为 0）
        return FakeLocator(count=0, raises=False)


def test_find_reward_button():
    """奖励按钮匹配：应容忍空白/全角空格差异，且不能把 1500 误配成 500。"""
    main = _load_main_module()

    def rewards(amount_texts):
        buttons = []
        for text in amount_texts:
            btn = FakeLocator(children={main.SIGN_REWARD_AMOUNT_CSS: FakeLocator(text)})
            buttons.append(btn)
        return FakeLocator(count=len(buttons), children={})

    class MultiLocator(FakeLocator):
        """支持 nth() 返回不同按钮的列表 locator。"""

        def __init__(self, items):
            super().__init__(count=len(items))
            self._items = items

        def nth(self, index):
            return self._items[index]

    def page_with(amount_texts):
        items = [
            FakeLocator(children={main.SIGN_REWARD_AMOUNT_CSS: FakeLocator(t)})
            for t in amount_texts
        ]
        return FakePage({main.SIGN_REWARD_BTN_CSS: MultiLocator(items)})

    # 普通空格
    ctx = type("Ctx", (), {"page": page_with(["500 积分", "抽奖券 × 1"])})()
    assert main.find_reward_button(ctx, "500 积分") is not None

    # 全角空格 + 不换行空格 + 多空格，都应命中
    for variant in ("500　积分", "500\u00a0积分", "500   积分", " 500 积分 "):
        ctx = type("Ctx", (), {"page": page_with([variant])})()
        assert main.find_reward_button(ctx, "500 积分") is not None, variant

    # 前缀相同的 1500 积分不能被误配成 500 积分
    ctx = type("Ctx", (), {"page": page_with(["1500 积分"])})()
    assert main.find_reward_button(ctx, "500 积分") is None

    # 页面异常时安全返回 None
    ctx = type("Ctx", (), {"page": FakePage(raises=True)})()
    assert main.find_reward_button(ctx, "500 积分") is None


def test_wait_sign_result_timeout():
    """所有成功信号都缺失时必须按时超时返回 False，不能死循环。"""
    main = _load_main_module()

    ctx = type("Ctx", (), {
        "page": FakePage(raises=True),
        "config": {"points_to_cny_rate": 2000},
    })()
    result = main.AccountResult(username="demo@example.com", points_before=0)

    started = time.time()
    # quiet_seconds=0 跳过静默期，只验证轮询本身会按时超时
    ok = main.wait_sign_result(ctx, result, timeout=1, quiet_seconds=0)
    elapsed = time.time() - started
    assert ok is False
    assert elapsed < 8, elapsed  # 必须在超时附近返回，不能无限轮询


def test_wait_sign_result_binding_required():
    """状态行出现绑定提示时必须立即返回 False，并把原因标记到 result。"""
    main = _load_main_module()

    status_locator = FakeLocator(text="签到前请先绑定手机号和微信")
    page = FakePage(elements={main.SIGN_MODAL_STATUS_CSS: status_locator})
    ctx = type("Ctx", (), {
        "page": page,
        "config": {"points_to_cny_rate": 2000},
    })()
    result = main.AccountResult(username="demo@example.com", points_before=0)

    started = time.time()
    # quiet_seconds=0 跳过静默期，验证命中绑定文案后不会空转到超时
    ok = main.wait_sign_result(ctx, result, timeout=30, quiet_seconds=0)
    elapsed = time.time() - started
    assert ok is False
    assert result.binding_required is True
    assert elapsed < 8, elapsed


def test_wait_sign_result_cap_rejected():
    """Cap redeem 403 已出现时应立即结束等待，不能空转到超时。"""
    main = _load_main_module()

    ctx = type("Ctx", (), {
        "page": FakePage(raises=True),
        "config": {"points_to_cny_rate": 2000},
        "net_logs": [
            "403 POST https://cap.rainyun.cn/d70bd4ba88/redeem "
            'body={"error":"Blocked by interaction checks","reason":"behavior_automated"}',
        ],
    })()
    result = main.AccountResult(username="demo@example.com", points_before=0)

    started = time.time()
    ok = main.wait_sign_result(ctx, result, timeout=30, quiet_seconds=0)
    elapsed = time.time() - started
    assert ok is False
    assert elapsed < 5, elapsed

    # 非 Cap /redeem 的失败请求不能触发提前结束
    ctx_other = type("Ctx", (), {
        "page": FakePage(raises=True),
        "config": {"points_to_cny_rate": 2000},
        "net_logs": ["403 POST https://api.rainyun.com/user/reward/tasks"],
    })()
    assert main._cap_redeem_rejected(ctx_other) is False
    assert main._cap_redeem_rejected(type("Ctx", (), {"net_logs": []})()) is False


def test_build_playwright_proxy():
    """账号代理 URL → Playwright proxy 配置：HTTP 带认证可用，SOCKS5 带认证明确报错。"""
    import browser as browser_layer

    assert browser_layer.build_playwright_proxy("") is None
    assert browser_layer.build_playwright_proxy("   ") is None

    cfg = browser_layer.build_playwright_proxy("http://user1:p%40ss@proxy.example.com:8080")
    assert cfg == {
        "server": "http://proxy.example.com:8080",
        "username": "user1",
        "password": "p@ss",
    }

    # 无认证代理只传 server
    assert browser_layer.build_playwright_proxy("http://proxy.example.com:8080") == {
        "server": "http://proxy.example.com:8080"
    }

    # https 代理同样可用
    assert browser_layer.build_playwright_proxy("https://user1:pass1@proxy.example.com:8443") == {
        "server": "https://proxy.example.com:8443",
        "username": "user1",
        "password": "pass1",
    }

    # Chromium 不支持带账号密码的 SOCKS5，必须给出明确报错
    try:
        browser_layer.build_playwright_proxy("socks5://user1:pass1@proxy.example.com:1080")
        raise AssertionError("socks5 带认证应报错")
    except ValueError as e:
        assert "SOCKS5" in str(e)

    # socks5 无认证允许
    assert browser_layer.build_playwright_proxy("socks5://proxy.example.com:1080") == {
        "server": "socks5://proxy.example.com:1080"
    }

    # 缺少协议、协议不支持或缺少端口都要报错
    for bad in ("proxy.example.com:8080", "ftp://proxy.example.com:21", "http://proxy.example.com"):
        try:
            browser_layer.build_playwright_proxy(bad)
            raise AssertionError(f"非法代理应报错: {bad}")
        except ValueError:
            pass

    # 端口非法时不能把原始 URL 片段（可能含未编码的密码）带进异常信息
    for bad in ("http://proxy.example.com:notaport", "http://user:abc#def@proxy.example.com:8080"):
        try:
            browser_layer.build_playwright_proxy(bad)
            raise AssertionError(f"非法端口应报错: {bad}")
        except ValueError as e:
            assert "abc" not in str(e) and "notaport" not in str(e), str(e)


def test_parse_account_proxy():
    """RAINYUN_ACCOUNT 第 5 个字段解析为账号代理，旧格式保持直连，日志脱敏。"""
    import account_parser

    original = os.environ.get("RAINYUN_ACCOUNT")
    try:
        os.environ["RAINYUN_ACCOUNT"] = json.dumps([
            ["user1@example.com", "pwd1", "false", ""],
            ["user2@example.com", "pwd2", "false", "", "http://u:p@proxy.example.com:31682"],
        ])
        accounts = account_parser.parse_accounts()
        assert len(accounts) == 2
        assert accounts[0].proxy == ""
        assert accounts[1].proxy == "http://u:p@proxy.example.com:31682"

        masked = account_parser.mask_proxy("http://u:secretpwd@proxy.example.com:31682")
        assert "secretpwd" not in masked
        assert masked == "http://***@proxy.example.com:31682"
        assert account_parser.mask_proxy("") == ""
        # 无认证 / IPv6 / 非法地址的脱敏分支
        assert account_parser.mask_proxy("http://proxy.example.com:8080") == "http://proxy.example.com:8080"
        assert account_parser.mask_proxy("http://u:p@[2001:db8::1]:8080") == "http://***@[2001:db8::1]:8080"
        assert account_parser.mask_proxy("host:8080") == "***"
    finally:
        if original is None:
            os.environ.pop("RAINYUN_ACCOUNT", None)
        else:
            os.environ["RAINYUN_ACCOUNT"] = original


def test_detect_sign_api_rejection():
    """提交接口 30107 必须识别为服务端拒绝；其他错误/成功响应不能误判。"""
    main = _load_main_module()

    assert main.detect_sign_api_rejection([
        {"via": "xhr", "url": "https://api.v2.rainyun.com/user/reward/tasks", "status": 400,
         "body": '{"code":30107,"message":"今天的签到奖励已经领取过了，请明天再来"}'},
    ]) is True
    # 响应体被截断时的兜底匹配
    assert main.detect_sign_api_rejection([
        {"status": 400, "body": '{"code":30107,"message":"今天的签到奖励已经领取过...'},
    ]) is True
    # 其他错误码（CSRF 403 / 成功 200 / 空记录）不算 30107
    assert main.detect_sign_api_rejection([
        {"status": 403, "body": '{"code":10012,"message":"CSRFToken 验证失败"}'},
        {"status": 200, "body": '{"code":200,"data":[]}'},
        {"status": 400, "body": ""},
    ]) is False
    assert main.detect_sign_api_rejection([]) is False
    assert main.detect_sign_api_rejection(None) is False


def test_wait_sign_result_server_rejected():
    """提交接口返回 30107 时必须立即标记 server_rejected 并结束等待，不空转到超时。"""
    main = _load_main_module()

    class FakeEvalPage(FakePage):
        """支持 evaluate 返回签到接口记录，其余 DOM 读取全部失败。"""

        def __init__(self, entries):
            super().__init__(raises=True)
            self._entries = entries

        def evaluate(self, script):
            return self._entries

    page = FakeEvalPage([
        {"via": "xhr", "url": "https://api.v2.rainyun.com/user/reward/tasks", "status": 400,
         "body": '{"code":30107,"message":"今天的签到奖励已经领取过了，请明天再来"}'},
    ])
    ctx = type("Ctx", (), {
        "page": page,
        "config": {"points_to_cny_rate": 2000},
        "net_logs": [],
    })()
    result = main.AccountResult(username="demo@example.com", points_before=114700)

    started = time.time()
    ok = main.wait_sign_result(ctx, result, timeout=30, quiet_seconds=0)
    elapsed = time.time() - started
    assert ok is False
    assert result.server_rejected is True
    assert elapsed < 5, elapsed


def test_sign_in_rainyun_invalid_proxy_fails_fast():
    """代理配置非法时必须在随机延时/启动浏览器前直接失败并给出明确原因。"""
    main = _load_main_module()
    from account_parser import Account

    account = Account("demo@example.com", "pwd", False, "", "socks5://u:p@proxy.example.com:1080")
    result = main.sign_in_rainyun(account, {})
    assert result.login_success is False
    assert result.sign_in_success is False
    assert "代理配置错误" in result.error_msg


class FakeMouse:
    """记录鼠标事件序列，供轨迹测试断言。"""

    def __init__(self):
        self.events = []

    def move(self, x, y, steps=1):
        self.events.append(("move", x, y, time.time()))

    def down(self):
        self.events.append(("down", time.time()))

    def up(self):
        self.events.append(("up", time.time()))

    def click(self, x, y):
        self.events.append(("click", x, y, time.time()))


class FakeTrajectoryPage:
    """只提供拟人点击所需的 page 接口。"""

    def __init__(self):
        self.mouse = FakeMouse()

    def evaluate(self, script):
        return [1280, 720]

    def wait_for_timeout(self, ms):
        return None


class FakeBoxLocator:
    """带固定 bounding_box 的 locator，不执行真实点击。"""

    def __init__(self, box):
        self._box = box
        self.clicked = 0

    def scroll_into_view_if_needed(self, timeout=None):
        return None

    def bounding_box(self):
        return self._box

    def click(self, timeout=None, force=False):
        self.clicked += 1


def test_human_like_click_trajectory():
    """点击轨迹必须多点、带弧度、有真实间隔与按压时长，不能是直线瞬移。"""
    import browser as browser_layer

    box = {"x": 500, "y": 300, "width": 100, "height": 40}
    page = FakeTrajectoryPage()
    locator = FakeBoxLocator(box)
    original = browser_layer._pointer_pos
    browser_layer._pointer_pos = None
    try:
        started = time.time()
        browser_layer.human_like_click(page, locator)
        elapsed = time.time() - started
    finally:
        browser_layer._pointer_pos = original

    moves = [e for e in page.mouse.events if e[0] == "move"]
    downs = [e for e in page.mouse.events if e[0] == "down"]
    ups = [e for e in page.mouse.events if e[0] == "up"]
    assert len(moves) >= 15, len(moves)
    assert len(downs) == 1 and len(ups) == 1
    assert ups[0][1] - downs[0][1] >= 0.03, "按下与抬起之间要有真实按压时长"
    assert locator.clicked == 0, "不能用 locator.click 合成点击"

    last_x, last_y = moves[-1][1], moves[-1][2]
    assert box["x"] <= last_x <= box["x"] + box["width"]
    assert box["y"] <= last_y <= box["y"] + box["height"]

    # 轨迹不能是直线：至少存在一个明显偏离首尾连线的中间点
    start = (moves[0][1], moves[0][2])
    end = (moves[-1][1], moves[-1][2])
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy) or 1.0
    max_dev = 0.0
    for _tag, x, y, _ts in moves[1:-1]:
        dev = abs((x - start[0]) * dy - (y - start[1]) * dx) / length
        max_dev = max(max_dev, dev)
    assert max_dev > 1.5, f"轨迹近似直线，最大偏移 {max_dev:.2f}px"
    assert elapsed >= 0.3, elapsed


def test_generate_summary_report():
    """通知排版：标题分级、单行账号摘要、失败原因截断、续费子行。"""
    main = _load_main_module()
    config = {"points_to_cny_rate": 2000}

    ok_a = main.AccountResult(
        username="demo_user_a", login_success=True, sign_in_success=True,
        points_before=55200, points_after=55700, points_earned=500,
    )
    ok_b = main.AccountResult(
        username="demo_user_b", login_success=True, sign_in_success=True,
        points_before=114700, points_after=115200, points_earned=500,
    )

    # 全成功：标题带计数，正文三行内，且不再有 ASCII 分隔线
    report = main.generate_summary_report([ok_a, ok_b], config, 492)
    assert main.build_notify_title([ok_a, ok_b]) == "✅ 雨云签到 全部成功（2/2）"
    assert report.startswith("**雨云签到 · ")
    assert "✅ 2/2 成功 ｜ +1000 积分（≈0.50 元） ｜ 耗时 8分12秒" in report
    assert "- ✅ **demo_user_a**：55200 → 55700（+500）" in report
    assert "- ✅ **demo_user_b**：114700 → 115200（+500）" in report
    assert "=" * 10 not in report

    # 部分失败：绑定前置条件直接显示简短原因，并带当前积分
    bound = main.AccountResult(
        username="demo_user_b", login_success=True, sign_in_success=False,
        points_after=114700, error_msg=main.SIGN_BINDING_FAIL_MSG,
        binding_required=True,
    )
    report = main.generate_summary_report([ok_a, bound], config, 543)
    assert main.build_notify_title([ok_a, bound]) == "⚠️ 雨云签到 部分失败（1/2）"
    assert "⚠️ 1/2 成功 ｜ +500 积分（≈0.25 元） ｜ 耗时 9分03秒" in report
    assert "- ❌ **demo_user_b**：未绑定手机号/微信（当前 114700）" in report

    # 登录失败与签到失败要区分
    login_fail = main.AccountResult(
        username="x", login_success=False, error_msg="账号或密码错误",
    )
    assert "登录失败：账号或密码错误" in main.generate_summary_report([login_fail], config)
    sign_fail = main.AccountResult(
        username="y", login_success=True,
        error_msg="未能确认签到结果（人机验证超时或提交失败）",
    )
    assert "签到失败：未能确认签到结果" in main.generate_summary_report([sign_fail], config)

    # 多行错误只取首行，超长错误截断加省略号
    multiline = main.AccountResult(
        username="z", login_success=True, error_msg="第一行错误\n第二行堆栈\n第三行",
    )
    line = [l for l in main.generate_summary_report([multiline], config).splitlines()
            if l.startswith("- ❌")][0]
    assert "第一行错误" in line and "第二行" not in line
    huge = main.AccountResult(username="w", login_success=True, error_msg="错" * 200)
    line = [l for l in main.generate_summary_report([huge], config).splitlines()
            if l.startswith("- ❌")][0]
    assert line.endswith("…") and len(line) < 140, line

    # 自动续费仅在启用时追加缩进子行
    renew = main.AccountResult(
        username="r", login_success=True, sign_in_success=True,
        auto_renew_enabled=True, renew_summary="续费: 1台成功, 0台跳过, 0台失败",
    )
    assert "  - 🔄 续费: 1台成功, 0台跳过, 0台失败" in main.generate_summary_report([renew], config)

    # 0 账号与全失败边界
    assert main.build_notify_title([]) == "❌ 雨云签到 未解析到账号"
    assert "未解析到任何账号" in main.generate_summary_report([], config)
    assert main.build_notify_title([login_fail]) == "❌ 雨云签到 全部失败（0/1）"

    # 不足一分钟只显示秒
    assert "耗时 42秒" in main.generate_summary_report([ok_a], config, 42)


def test_try_restore_session():
    """Cookie 缓存探测：既不能被 SPA 瞬时跳登录页骗过，也不能放过真失效。"""
    main = _load_main_module()
    from account_parser import Account

    dashboard_url = "https://app.rainyun.com/dashboard"

    class ProbeLocator:
        def __init__(self, page, selector):
            self._page = page
            self._selector = selector

        def count(self):
            page = self._page
            if self._selector == main.SIGN_CARD_XPATH:
                index = page.card_polls
                page.card_polls += 1
                if page.card_after is None:
                    return 0
                return 1 if index >= page.card_after else 0
            if self._selector == main.APP_SHELL_XPATH:
                return 1 if page.shell else 0
            return 0

    class ProbePage:
        def __init__(self, urls, card_after=None, shell=False):
            self._urls = urls
            self.card_after = card_after
            self.shell = shell
            self.card_polls = 0
            self.ticks = 0

        def goto(self, *args, **kwargs):
            return None

        @property
        def url(self):
            value = self._urls[min(self.ticks, len(self._urls) - 1)]
            self.ticks += 1
            return value

        def locator(self, selector):
            return ProbeLocator(self, selector)

    class ProbeContext:
        def add_cookies(self, cookies):
            return None

    class FakeClock:
        def __init__(self):
            self.now = 1000.0

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    account = Account("test-user", "test-pass")
    original_path = main.cookie_cache_path
    original_time = main.time
    try:
        with tempfile.TemporaryDirectory(prefix="rainyun-session-") as tmp:
            cache_path = os.path.join(tmp, "rainyun_test.json")

            def write_cache():
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump({"cookies": [{
                        "name": "rain-session",
                        "value": "fake",
                        "domain": ".rainyun.com",
                        "path": "/",
                        "expires": 9999999999,
                    }]}, f)

            def probe(urls, card_after=None, shell=False):
                main.time = FakeClock()
                ctx = types.SimpleNamespace(
                    page=ProbePage(urls, card_after=card_after, shell=shell),
                    context=ProbeContext(),
                )
                return main.try_restore_session(ctx, account)

            main.cookie_cache_path = lambda username: cache_path

            # 事故复现：有效会话被 SPA 瞬时带到 /auth/login，随后落到 dashboard。
            # 必须判有效，且不能删掉有效缓存。
            write_cache()
            assert probe(
                [main.EARN_URL, main.LOGIN_URL, main.LOGIN_URL, dashboard_url],
                shell=True,
            ) is True
            assert os.path.exists(cache_path), "瞬时跳登录页不应删除有效缓存"

            # 真失效：连续停留在登录页超过宽限期 -> 放弃探测，但保留缓存
            write_cache()
            assert probe([main.LOGIN_URL]) is False
            assert os.path.exists(cache_path), "探测失败不应删除缓存（会话可能仍有效）"

            # 签到卡片渲染：判有效且保留缓存
            write_cache()
            assert probe([main.EARN_URL], card_after=2) is True
            assert os.path.exists(cache_path), "有效缓存不应被删除"

            # 既不跳登录也不出卡片/骨架：超时同样保留缓存
            write_cache()
            assert probe([main.EARN_URL]) is False
            assert os.path.exists(cache_path), "探测超时不应删除缓存"

            # 缓存里的 Cookie 全部过期：确定不可用，删除文件
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump({"cookies": [{
                    "name": "rain-session",
                    "value": "fake",
                    "domain": ".rainyun.com",
                    "path": "/",
                    "expires": 1,
                }]}, f)
            assert probe([main.EARN_URL]) is False
            assert not os.path.exists(cache_path), "全部过期的缓存应被删除"
    finally:
        main.cookie_cache_path = original_path
        main.time = original_time


def test_do_login_already_logged_in():
    """登录页被重定向到落地页说明会话仍有效：必须直接成功，不能再等登录表单。"""
    main = _load_main_module()
    dashboard_url = "https://app.rainyun.com/dashboard"

    class NoFormLocator:
        def wait_for(self, *args, **kwargs):
            raise AssertionError("已登录时不应等待登录表单")

        def fill(self, *args, **kwargs):
            raise AssertionError("已登录时不应填写登录表单")

        def click(self, *args, **kwargs):
            raise AssertionError("已登录时不应点击登录按钮")

    class RedirectedPage:
        def __init__(self):
            self._url = main.LOGIN_URL

        def goto(self, *args, **kwargs):
            # 雨云行为：会话有效时 /auth/login 会跳到默认落地页
            self._url = dashboard_url

        @property
        def url(self):
            return self._url

        def title(self):
            return "总览 | 雨云"

        def locator(self, selector):
            return NoFormLocator()

    # 场景 1：goto 返回时已完成跳转，直接短路
    ctx = types.SimpleNamespace(page=RedirectedPage(), config={"timeout": 20})
    assert main.do_login(ctx, "test-user", "test-pass") is True

    # 场景 2：goto 返回时仍在登录页，等表单超时时才完成跳转，也要判成功
    class SlowRedirectLocator:
        def __init__(self, page):
            self._page = page

        def wait_for(self, *args, **kwargs):
            self._page._url = dashboard_url
            raise main.PWTimeout("timeout")

    class SlowRedirectPage(RedirectedPage):
        def goto(self, *args, **kwargs):
            return None

        def locator(self, selector):
            return SlowRedirectLocator(self)

    ctx = types.SimpleNamespace(page=SlowRedirectPage(), config={"timeout": 20})
    assert main.do_login(ctx, "test-user", "test-pass") is True


def test_solve_cap_captcha():
    """Cap 人机验证：弹窗/组件缺失、点击成功、点击失败、超时各分支都要走对。"""
    main = _load_main_module()

    def make_page(dialog_shown=True, widget_ok=True, click_hides=True,
                  checkbox_count=1, trigger_count=1, checkbox_click_error=None):
        dialog = FakeLocator(count=1, visible=dialog_shown)
        if not dialog_shown:
            dialog._wait_error = main.PWTimeout("dialog not visible")
        widget = FakeLocator(count=1)
        if not widget_ok:
            widget._wait_error = RuntimeError("widget not attached")
        checkbox = FakeLocator(count=checkbox_count, click_error=checkbox_click_error)
        trigger = FakeLocator(count=trigger_count)
        page = FakePage({
            main.CAP_DIALOG_CSS: dialog,
            main.CAP_WIDGET_CSS: widget,
            main.CAP_CHECKBOX_CSS: checkbox,
            main.CAP_TRIGGER_CSS: trigger,
        })
        clicks = []

        def fake_click(p, loc):
            clicks.append(loc)
            if click_hides:
                dialog._visible = False

        return page, dialog, widget, checkbox, trigger, clicks, fake_click

    def run(page, fake_click, **kwargs):
        ctx = type("Ctx", (), {"page": page})()
        original = main.human_like_click
        main.human_like_click = fake_click
        try:
            return main.solve_cap_captcha(ctx, **kwargs)
        finally:
            main.human_like_click = original

    # 1) 弹窗根本没出现：按无 Cap 流程返回 not_shown，且不点击
    page, dialog, _widget, checkbox, _trigger, clicks, fake_click = make_page(dialog_shown=False)
    assert run(page, fake_click, dialog_timeout=0.2) == "not_shown"
    assert dialog.wait_state == "visible", "等弹窗必须用 visible，不能用 attached"
    assert not clicks and checkbox.clicked == 0

    # 2) 弹窗出现但 widget 未挂载：返回 widget_missing，不能误报成「没弹窗」
    page, _dialog, widget, _checkbox, _trigger, clicks, fake_click = make_page(widget_ok=False)
    assert run(page, fake_click, dialog_timeout=0.2) == "widget_missing"
    assert widget.wait_state == "attached", "等 widget 挂载必须用 attached"
    assert not clicks

    # 3) 正常路径：点 checkbox，弹窗关闭 → clicked；必须真的轮询过可见性
    page, dialog, _widget, checkbox, _trigger, clicks, fake_click = make_page()
    assert run(page, fake_click, dialog_timeout=0.2, solve_timeout=5) == "clicked"
    assert clicks == [checkbox], "应优先点击 checkbox 本体"
    assert dialog.visible_calls >= 1, "必须轮询弹窗是否关闭，不能点击后直接返回"

    # 4) checkbox 取不到时回退到 trigger 容器
    page, _dialog, _widget, _checkbox, trigger, clicks, fake_click = make_page(checkbox_count=0)
    assert run(page, fake_click, dialog_timeout=0.2, solve_timeout=5) == "clicked"
    assert clicks == [trigger], "checkbox 缺失时应回退点 trigger"

    # 5) trigger 也取不到时回退到 widget 宿主（trigger 是 inset:0 铺满宿主的）
    page, _dialog, widget, _checkbox, _trigger, clicks, fake_click = make_page(
        checkbox_count=0, trigger_count=0
    )
    assert run(page, fake_click, dialog_timeout=0.2, solve_timeout=5) == "clicked"
    assert clicks == [widget], "选择器全部失效时应回退点 widget 宿主"

    # 6) 拟人点击与回退点击都失败 → error
    page, _dialog, _widget, _checkbox, _trigger, _clicks, _fake = make_page(
        checkbox_click_error=RuntimeError("not clickable")
    )

    def failing_click(p, loc):
        raise RuntimeError("human click failed")

    assert run(page, failing_click, dialog_timeout=0.2, solve_timeout=5) == "error"

    # 7) 点击后弹窗一直不关：在 solve_timeout 附近返回 timeout，不能死循环
    page, dialog, _widget, _checkbox, _trigger, clicks, fake_click = make_page(click_hides=False)
    started = time.time()
    assert run(page, fake_click, dialog_timeout=0.2, solve_timeout=1) == "timeout"
    elapsed = time.time() - started
    assert clicks
    assert 0.5 <= elapsed < 5, elapsed
    assert dialog.visible_calls >= 1


def main():
    with tempfile.TemporaryDirectory(prefix="captcha-test-") as tmp:
        test_assignment()
        print("assignment: ok")
        test_assignment_prefers_all_passing()
        print("assignment threshold: ok")
        test_low_keypoint_guard(tmp)
        print("low keypoint guard: ok")
        test_similarity(tmp)
        print("similarity: ok")
        test_quality_check(tmp)
        print("quality check: ok")
        test_upscale_fallback(tmp)
        print("upscale fallback: ok")
        test_candidate_merge()
        print("candidate merge: ok")
        test_sift_localize(tmp)
        print("sift localize: ok")
        test_hybrid_recovery(tmp)
        print("hybrid recovery: ok")
        test_template_localize(tmp)
        print("template localize: ok")
        test_helpers()
        print("helpers: ok")
        test_debug_dump(tmp)
        print("debug dump/prune: ok")
        test_classify_sign_state()
        print("classify sign state: ok")
        test_try_restore_session()
        print("try restore session: ok")
        test_do_login_already_logged_in()
        print("do login already logged in: ok")
        test_chromium_version_pick()
        print("chromium version pick: ok")
        test_find_reward_button()
        print("find reward button: ok")
        test_wait_sign_result_timeout()
        print("wait sign result timeout: ok")
        test_wait_sign_result_binding_required()
        print("wait sign result binding required: ok")
        test_wait_sign_result_cap_rejected()
        print("wait sign result cap rejected: ok")
        test_build_playwright_proxy()
        print("build playwright proxy: ok")
        test_parse_account_proxy()
        print("parse account proxy: ok")
        test_detect_sign_api_rejection()
        print("detect sign api rejection: ok")
        test_wait_sign_result_server_rejected()
        print("wait sign result server rejected: ok")
        test_sign_in_rainyun_invalid_proxy_fails_fast()
        print("sign in rainyun invalid proxy fails fast: ok")
        test_human_like_click_trajectory()
        print("human like click trajectory: ok")
        test_generate_summary_report()
        print("generate summary report: ok")
        test_solve_cap_captcha()
        print("solve cap captcha: ok")
    print("ALL_TESTS_PASSED")


if __name__ == "__main__":
    main()
