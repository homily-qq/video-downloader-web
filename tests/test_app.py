import unittest

import app as dl


class TestHelpers(unittest.TestCase):
    def test_extract_url_from_share_text(self):
        text = "看看这个视频 https://youtu.be/dQw4w9WgXcQ，太棒了！"
        self.assertEqual(dl.extract_url(text), "https://youtu.be/dQw4w9WgXcQ")

    def test_extract_url_empty(self):
        self.assertEqual(dl.extract_url("没有链接的纯文本"), "")

    def test_detect_platform(self):
        cases = {
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "youtube",
            "https://youtu.be/dQw4w9WgXcQ": "youtube",
            "https://www.tiktok.com/@user/video/123456": "tiktok",
            "https://x.com/user/status/123456": "x",
            "https://www.instagram.com/reel/abc123/": "instagram",
            "https://v.douyin.com/abcdef/": "douyin",
            "https://weixin.qq.com/sph/AbCdEf123": "wechat_channels",
            "https://example.com/video.mp4": None,
        }
        for url, expected in cases.items():
            self.assertEqual(dl.detect_platform(url), expected, msg=url)

    def test_sanitize_filename(self):
        self.assertEqual(dl.sanitize_filename('test:/\\*?"<>| name  '), "test name")
        self.assertEqual(dl.sanitize_filename("   "), "video")

    def test_token_store_and_rate_limiter(self):
        store = dl.TokenStore(ttl=60, max_items=2)
        t1 = store.put({"k": 1})
        self.assertEqual(store.get(t1), {"k": 1})

        limiter = dl.RateLimiter(per_min=2, per_hour=5)
        self.assertTrue(limiter.allow("1.2.3.4"))
        self.assertTrue(limiter.allow("1.2.3.4"))
        self.assertFalse(limiter.allow("1.2.3.4"))


if __name__ == "__main__":
    unittest.main()
