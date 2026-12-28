"""附件层的离线测试：全部用临时目录里的合成图片，不接触真实附件或网络。"""
import hashlib
import io
import os
from pathlib import Path
import tempfile
import unittest

from PIL import Image

from relay import attachments


class AttachmentBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / 'work'
        self.work.mkdir()
        self.store = attachments.AttachmentStore(self.root / 'attachments')

    def make_png(self, name, size, color=(20, 120, 200), mode='RGB', **save):
        path = self.work / name
        Image.new(mode, size, color).save(path, 'PNG', **save)
        return path

    def add(self, path, **kw):
        opts = dict(roots=(self.work,), max_bytes=8 * 1024 * 1024, max_side=1600,
                    max_pixels=4_000_000, retention_seconds=2700)
        opts.update(kw)
        return self.store.add('sess-1', str(path), **opts)

    def assertCode(self, code, fn):
        with self.assertRaises(attachments.AttachmentError) as caught:
            fn()
        self.assertEqual(caught.exception.code, code)
        self.assertRegex(caught.exception.message, r'[\u4e00-\u9fff]')


class AttachmentStoreTests(AttachmentBase):
    def test_register_metadata_and_list(self):
        path = self.make_png('screen.png', (400, 300))
        att = self.add(path)
        self.assertRegex(att.attachment_id, r'^img_[0-9a-f]{16}$')
        self.assertEqual((att.width, att.height), (400, 300))
        self.assertEqual(att.format, 'PNG')
        self.assertEqual(att.original_size, path.stat().st_size)
        self.assertEqual(att.sha256, hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(len(att.pixel_sha256), 64)
        self.assertGreater(att.file_size, 100)
        self.assertEqual(att.expires_at, att.created_at + 2700)
        self.assertNotIn('stored_name', att.public())
        self.assertNotIn('sha256', att.public())
        rows = self.store.list('sess-1')
        self.assertEqual([a.attachment_id for a in rows], [att.attachment_id])
        self.assertEqual(self.store.list('sess-2'), [])
        # Expiry is enforced by get().
        self.store.get('sess-1', att.attachment_id, now=att.created_at + 1)
        self.assertCode('attachment_expired',
                        lambda: self.store.get('sess-1', att.attachment_id, now=att.expires_at))
        jpeg = self.store.read_jpeg(att)
        self.assertEqual(jpeg[:2], b'\xff\xd8')

    def test_cross_session_lookup_is_not_found(self):
        att = self.add(self.make_png('a.png', (50, 50)))
        with self.assertRaises(attachments.AttachmentError) as caught:
            self.store.get('other-session', att.attachment_id)
        self.assertEqual(caught.exception.code, 'attachment_not_found')
        self.assertCode('invalid_session', lambda: self.store.list('../etc'))
        self.assertCode('attachment_not_found', lambda: self.store.get('sess-1', '../../x'))

    def test_path_outside_workdir_and_symlink_are_rejected(self):
        outside = self.root / 'outside.png'
        Image.new('RGB', (20, 20), (1, 2, 3)).save(outside, 'PNG')
        self.assertCode('image_path_invalid', lambda: self.add(outside))
        link = self.work / 'link.png'
        link.symlink_to(outside)
        self.assertCode('image_path_invalid', lambda: self.add(link))
        self.assertCode('image_path_invalid', lambda: self.add('../outside.png'))
        self.assertCode('image_not_found', lambda: self.add(self.work / 'missing.png'))

    def test_resize_and_pixel_cap(self):
        path = self.make_png('big.png', (3000, 1500))
        att = self.add(path, max_side=1600, max_pixels=2_000_000)
        self.assertEqual((att.width, att.height), (3000, 1500))
        self.assertLessEqual(max(att.processed_width, att.processed_height), 1600)
        self.assertLessEqual(att.processed_width * att.processed_height, 2_000_000)
        # More than 4x the pixel cap is refused before decoding the full image.
        huge = self.work / 'huge.png'
        Image.new('RGB', (4000, 4000), (0, 0, 0)).save(huge, 'PNG')
        self.assertCode('image_too_large', lambda: self.add(huge, max_pixels=1000))

    def test_format_alpha_and_animation_rules(self):
        gif = self.work / 'anim.gif'
        frames = [Image.new('RGB', (20, 20), c) for c in ((1, 1, 1), (2, 2, 2))]
        frames[0].save(gif, save_all=True, append_images=frames[1:], format='GIF')
        self.assertCode('image_format_unsupported', lambda: self.add(gif))
        rgba = Image.new('RGBA', (30, 30), (255, 0, 0, 0))
        path = self.work / 'alpha.png'
        rgba.save(path, 'PNG')
        att = self.add(path)
        self.assertEqual(att.processed_width, 30)
        # Transparent pixels are flattened onto white before JPEG encoding.
        img = Image.open(io.BytesIO(self.store.read_jpeg(att))).convert('RGB')
        r, g, b = img.getpixel((10, 10))
        self.assertTrue(r > 240 and g > 240 and b > 240)
        bad = self.work / 'empty.png'
        bad.write_bytes(b'not an image')
        self.assertCode('image_invalid', lambda: self.add(bad))

    def test_unicode_name_is_kept_without_path(self):
        path = self.make_png('屏幕截图.png', (30, 20))
        att = self.add(path)
        self.assertEqual(att.name, '屏幕截图.png')
        self.assertEqual(att.public()['name'], '屏幕截图.png')


class ImageProcessingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make_jpeg(self, size, color=(255, 255, 255)):
        buf = io.BytesIO()
        Image.new('RGB', size, color).save(buf, 'JPEG', quality=90)
        return buf.getvalue()

    def test_split_tiles_cover_every_row_without_overlap(self):
        data = self.make_jpeg((200, 1000))
        tiles = attachments.split_tiles(data, tile_height=300, max_tiles=4)
        self.assertEqual([t['index'] for t in tiles], [0, 1, 2, 3])
        self.assertEqual([t['total'] for t in tiles], [4, 4, 4, 4])
        boxes = [t['box'] for t in tiles]
        self.assertEqual(boxes[0][1], 0)
        self.assertEqual(sum(b[3] for b in boxes), 1000)
        for prev, cur in zip(boxes, boxes[1:]):
            self.assertEqual(prev[1] + prev[3], cur[1])
        for tile in tiles:
            self.assertEqual(Image.open(io.BytesIO(tile['jpeg'])).size[0], 200)

    def test_split_tiles_short_image_is_one_block(self):
        tiles = attachments.split_tiles(self.make_jpeg((100, 100)), tile_height=300, max_tiles=4)
        self.assertEqual(len(tiles), 1)
        self.assertEqual(tiles[0]['box'], [0, 0, 100, 100])

    def test_crop_region_and_invalid_box(self):
        data = self.make_jpeg((100, 100), (255, 0, 0))
        out, size = attachments.crop_region(data, (10, 20, 30, 40))
        self.assertEqual(size, (30, 40))
        with self.assertRaises(attachments.AttachmentError) as caught:
            attachments.crop_region(data, (95, 95, 10, 10))
        self.assertEqual(caught.exception.code, 'invalid_region')


if __name__ == '__main__':
    unittest.main()
