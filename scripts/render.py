#!/usr/bin/env python3
"""Compose a classic Redthread collage offline from the photo and its platform cutout."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
import random
import struct
import sys
from functools import lru_cache
from pathlib import Path

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat, __version__ as PILLOW_VERSION
except ImportError:
    print('DEPENDENCY_MISSING: Install Pillow: python -m pip install Pillow', file=sys.stderr)
    raise SystemExit(2)

import check_font_glyphs as glyphs
import recolor_theme_paper as paper
import render_connector as connector
from palette import derive_palette, _contrast as palette_contrast

ROOT = Path(__file__).resolve().parents[1]
FONT = ROOT / 'assets/fonts/dartsfont/DartsFont-Regular.ttf'
PAPER = ROOT / 'assets/paper/theme-fiber-paper.jpg'
TEMPLATES = ROOT / 'assets/connectors/templates.json'
CANVAS = (1200, 1600)
PANEL = (1200, 800)
ACCENT = '#8F2634'


class RenderError(ValueError):
    def __init__(self, code, message, remedy='', details=None):
        self.code, self.message, self.remedy = code, message, remedy
        self.details = details or {}
        super().__init__(f'{code}: {message}' + (f' {remedy}' if remedy else ''))


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def normalized_point(value, field):
    if (not isinstance(value, list) or len(value) != 2 or
            any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or not 0 <= v <= 1 for v in value)):
        raise RenderError('INVALID_CONFIG', f'{field} must contain two numbers between 0 and 1.')
    return value


def normalized_box(value, field):
    if (not isinstance(value, list) or len(value) != 4 or
            any(not isinstance(v, (int, float)) or isinstance(v, bool) or
                not math.isfinite(v) or not 0 <= v <= 1 for v in value) or
            value[0] >= value[2] or value[1] >= value[3]):
        raise RenderError('INVALID_CONFIG', f'{field} must be [left, top, right, bottom] within 0–1, with positive width and height.')
    return value


def read_config(path):
    try:
        if str(path) == '-':
            text, base_dir = sys.stdin.read(), Path.cwd()
        else:
            path = Path(path).expanduser().resolve()
            text, base_dir = path.read_text(encoding='utf-8'), path.parent
        data = json.loads(text)
    except (OSError, ValueError) as exc:
        raise RenderError('INVALID_CONFIG', str(exc), 'Provide a readable JSON brief, or pass a JSON object on stdin with --config -.') from exc
    return validate_config(data, base_dir)


def read_config_json(text):
    """Parse an inline JSON brief as data; resolve image paths from the cwd."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise RenderError('INVALID_CONFIG', str(exc), 'Pass a valid JSON object to --config-json.') from exc
    return validate_config(data, Path.cwd())


def artifact_relative_path(path):
    """Return a cwd-relative POSIX path, or None for a file outside the cwd."""
    try:
        return Path(path).resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return None


def validate_config(data, base_dir):
    if not isinstance(data, dict):
        raise RenderError('INVALID_CONFIG', 'The brief must be a JSON object.')
    unknown = set(data) - {'source', 'mask', 'english', 'japanese', 'theme', 'accent', 'silhouette',
                           'glow', 'seed', 'anchor', 'head_box', 'upper_body_box', 'protected_boxes'}
    if unknown:
        raise RenderError('INVALID_CONFIG', 'Unknown fields: ' + ', '.join(sorted(unknown)))
    for name in ('source', 'mask'):
        if not isinstance(data.get(name), str) or not data[name].strip():
            raise RenderError('INVALID_CONFIG', f'{name} must be an image path.',
                              'Supply the original and its full-size platform mask or transparent PNG.')
        path = Path(data[name]).expanduser()
        data[name] = (base_dir / path).resolve()
    for name, allowed in [('english', (3, 4)), ('japanese', (2,))]:
        parts = data.get(name)
        if not isinstance(parts, list) or len(parts) not in allowed or any(not isinstance(t, str) or not t.strip() for t in parts):
            raise RenderError('INVALID_CONFIG', f'{name} requires {allowed} nonempty text fragments.')
        data[name] = [t.strip() for t in parts]
    if any(len(t) > 40 or '\n' in t for t in data['english']):
        raise RenderError('COPY_TOO_LONG', 'Each English fragment must be one line, at most 40 characters.', 'Use 3–4 short phrases; 2–3 words per phrase usually fit.')
    if any(len(t) > 40 or len(t.splitlines()) > 3 or any(len(s) > 12 for s in t.splitlines()) for t in data['japanese']):
        raise RenderError('COPY_TOO_LONG', 'Each Japanese block supports up to three short lines, at most 12 characters per line.', 'Use explicit \\n line breaks or shorter text.')
    if 'anchor' in data:
        normalized_point(data['anchor'], 'anchor')
    if 'head_box' in data:
        normalized_box(data['head_box'], 'head_box')
    if 'upper_body_box' in data:
        normalized_box(data['upper_body_box'], 'upper_body_box')
        body, head = data['upper_body_box'], data.get('head_box')
        if head is not None and any(body[i] > head[i] if i < 2 else body[i] < head[i] for i in range(4)):
            raise RenderError('INVALID_CONFIG', 'upper_body_box must include the complete head_box and the visible body down to at least the waist, when present.')
    if 'protected_boxes' in data:
        if not isinstance(data['protected_boxes'], list) or len(data['protected_boxes']) > 8:
            raise RenderError('INVALID_CONFIG', 'protected_boxes must be a list of at most eight rectangles.')
        for box in data['protected_boxes']:
            normalized_box(box, 'protected_boxes entry')
    if 'theme' in data:
        try:
            paper.parse_color(data['theme'])
        except (ValueError, TypeError, AttributeError, argparse.ArgumentTypeError) as exc:
            raise RenderError('INVALID_CONFIG', 'theme must be a hexadecimal color such as #B4B9A8.') from exc
    for field in ('accent', 'silhouette', 'glow'):
        if field in data:
            value = data[field]
            if (not isinstance(value, str) or len(value) != 7 or value[0] != '#' or
                    any(character not in '0123456789abcdefABCDEF' for character in value[1:])):
                raise RenderError('INVALID_CONFIG', f'{field} must be a six-digit hexadecimal color such as #8F2634.')
    if not isinstance(data.get('seed', 29), int) or isinstance(data.get('seed'), bool):
        raise RenderError('INVALID_CONFIG', 'seed must be an integer.')
    data.setdefault('seed', 29)
    return data


def check_glyphs(texts):
    if not FONT.is_file():
        raise RenderError('ASSET_MISSING', str(FONT), 'Restore the original assets directory.')
    missing = []
    try:
        cmaps = glyphs.unicode_cmaps(FONT)
        for char in ''.join(texts):
            if char.isspace():
                continue
            if not any((fmt == 4 and glyphs.glyph4(table, ord(char))) or
                       (fmt == 12 and glyphs.glyph12(table, ord(char))) for fmt, table in cmaps):
                missing.append(char)
    except (OSError, ValueError, IndexError, struct.error, SystemExit) as exc:
        raise RenderError('ASSET_INVALID', f'The bundled DartsFont cannot be parsed: {exc}', 'Restore assets/fonts/dartsfont/DartsFont-Regular.ttf from the original package.') from exc
    if missing:
        raise RenderError('MISSING_GLYPHS', 'DartsFont does not contain: ' + ''.join(dict.fromkeys(missing)), 'Rewrite these characters using the original font’s supported letters or kana; do not substitute the font.')


def supplied_mask(path, source_size):
    try:
        with Image.open(path) as original:
            im = ImageOps.exif_transpose(original)
            if im.size != source_size:
                raise RenderError('MASK_SIZE', f'Mask {im.size} does not match oriented source {source_size}.',
                                  'Ask the host segmentation tool for a full-size mask or transparent PNG. Do not crop, resize or guess its position.')
            alpha = None
            if im.mode in ('RGBA', 'LA'):
                alpha = im.getchannel('A')
            elif im.mode == 'P' and 'transparency' in im.info:
                alpha = im.convert('RGBA').getchannel('A')
            if alpha is not None and alpha.getextrema()[0] < 255:
                # A host cutout contributes only alpha, never its modified RGB.
                mask, channel = alpha, 'alpha'
            elif im.mode in ('1', 'L', 'LA'):
                mask, channel = im.convert('L'), 'grayscale'
            elif im.mode in ('RGB', 'RGBA', 'P'):
                red, green, blue = im.convert('RGB').split()
                if ImageChops.difference(red, green).getbbox() or ImageChops.difference(red, blue).getbbox():
                    raise RenderError('MASK_FORMAT', 'The supplied mask is a color image without usable transparency.',
                                      'Use the host tool\'s full-size transparent cutout or a grayscale mask with white foreground. An opaque color photo is not a mask.')
                mask, channel = red, 'grayscale'
            else:
                raise RenderError('MASK_FORMAT', f'Unsupported mask image mode: {im.mode}.',
                                  'Supply an 8-bit grayscale mask or a full-size transparent PNG from the host segmentation tool.')
    except OSError as exc:
        raise RenderError('MASK_UNREADABLE', str(exc), 'Supply a readable grayscale mask or full-size transparent PNG.') from exc
    extrema = mask.getextrema()
    if extrema[1] < 128:
        raise RenderError('EMPTY_MASK', 'The supplied mask or transparent cutout does not contain a foreground subject.')
    if extrema[0] >= 128:
        raise RenderError('FULL_MASK', 'The supplied mask has no background pixels below 50% opacity.',
                          'Use a subject mask with background pixels; a full image rectangle does not select a subject.')
    return mask, channel


def get_mask(config, source):
    mask, channel = supplied_mask(config['mask'], source.size)
    return mask, {'method': 'supplied-mask', 'sha256': sha256(config['mask']),
                  'mask_channel': channel, 'subject_selection': 'platform cutout; inspect visually'}


EDGE_ALPHA_THRESHOLD = 5


def _edge_evidence_bbox(alpha):
    """Read cut evidence without changing the alpha used to render or protect."""
    return alpha.point(lambda value: 255 if value >= EDGE_ALPHA_THRESHOLD else 0).getbbox()


def framing_candidates(source, mask, head_box=None, protected_boxes=None, anchor=None, upper_body_box=None,
                       *, _margin_fraction=1, _fit_scale=None, _relax_edges=False):
    """Prefer a full photo; preserve the protected regions when it must be fitted.

    ``_relax_edges`` is used only by the adaptive stage: when the protected
    region must be fitted inside the panel, existing source cuts are no longer
    pinned to a canvas edge, so opposite cuts cannot make a photo unusable.
    """
    if source.size != mask.size:
        raise RenderError('MASK_SIZE', f'Mask {mask.size} does not match oriented source {source.size}.', 'Create a mask from the EXIF-oriented source, at the same pixel dimensions.')
    if mask.getbbox() is None or mask.getextrema()[1] < 128:
        raise RenderError('EMPTY_MASK', 'The mask does not contain a foreground subject.')
    cover_scale = max(PANEL[0] / source.width, PANEL[1] / source.height)
    scale = cover_scale if _fit_scale is None else _fit_scale
    resized = (math.ceil(source.width * scale), math.ceil(source.height * scale))
    # Integer image dimensions can differ from the ideal scale by under one
    # pixel. Safety checks must use the transform Pillow actually applies.
    raster_scale = [resized[i] / source.size[i] for i in (0, 1)]
    source_bbox = mask.getbbox()
    edge_bbox = _edge_evidence_bbox(mask)
    source_edge_cuts = [edge_bbox[0] == 0, edge_bbox[1] == 0,
                        edge_bbox[2] == source.width, edge_bbox[3] == source.height]
    touches_bottom = edge_bbox[3] >= source.height - 2
    fit_scale = min(PANEL[0] / (source_bbox[2] - source_bbox[0]), PANEL[1] / (source_bbox[3] - source_bbox[1]))
    geometry = {'source_size': list(source.size), 'subject_bbox': list(source_bbox),
                'panel_size': list(PANEL), 'alpha_support': 'all nonzero source alpha', 'minimum_cover_scale': cover_scale,
                'edge_evidence_alpha_threshold': EDGE_ALPHA_THRESHOLD,
                'source_edge_cuts': source_edge_cuts, 'safety_margins_reduced': _margin_fraction == 0,
                'maximum_subject_scale': fit_scale,
                'subject_size_at_cover': [(source_bbox[2] - source_bbox[0]) * cover_scale,
                                          (source_bbox[3] - source_bbox[1]) * cover_scale],
                'background_size_at_subject_fit': [source.width * fit_scale, source.height * fit_scale]}
    def crop_bounds(box):
        result = []
        for i in (0, 1):
            low = math.ceil(box[i + 2] * raster_scale[i] - PANEL[i] - 1e-8)
            high = math.floor(box[i] * raster_scale[i] + 1e-8)
            # Visible source cuts must touch the canvas, or remain outside it
            # after an allowed body crop. They must never float inside a gap.
            pin = _fit_scale is None or not _relax_edges or resized[i] >= PANEL[i]
            if pin and (_fit_scale is None or source_edge_cuts[i]):
                low = max(0, low)
            if pin and (_fit_scale is None or source_edge_cuts[i + 2]):
                high = min(resized[i] - PANEL[i], high)
            result.append((low, high))
        return result

    def feasible(bounds):
        return all(low <= high for low, high in bounds)

    def union(a, b):
        return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]

    def pixels(box):
        return [box[i] * source.size[i % 2] for i in range(4)]

    head_pixels, head_margin, required = None, 0, None
    if head_box is not None:
        normalized_box(head_box, 'head_box')
        head_pixels = pixels(head_box)
        region = (math.floor(head_pixels[0]), math.floor(head_pixels[1]),
                  math.ceil(head_pixels[2]), math.ceil(head_pixels[3]))
        if mask.crop(region).getbbox() is None:
            raise RenderError('HEAD_REGION_INVALID', 'The supplied head box contains no foreground alpha.',
                              'Check the complete-head annotation and aligned mask; this is not semantic head detection.')
        head_margin = _margin_fraction * max(2, .02 * max(head_pixels[2] - head_pixels[0], head_pixels[3] - head_pixels[1]))
        panel_margin = head_margin * max(raster_scale)
        required = [max(0, head_pixels[0] - panel_margin / raster_scale[0]),
                    max(0, head_pixels[1] - panel_margin / raster_scale[1]),
                    min(source.width, head_pixels[2] + panel_margin / raster_scale[0]),
                    min(source.height, head_pixels[3] + panel_margin / raster_scale[1])]
        geometry.update({'head_box_source': head_pixels, 'head_margin_source_pixels': head_margin})
    if upper_body_box is not None:
        normalized_box(upper_body_box, 'upper_body_box')
        body_pixels = pixels(upper_body_box)
        if head_pixels and any(body_pixels[i] > head_pixels[i] if i < 2 else body_pixels[i] < head_pixels[i] for i in range(4)):
            raise RenderError('INVALID_CONFIG', 'upper_body_box must include head_box.')
    else:
        # Older callers remain safe: without a waist annotation, keep the
        # entire visible subject instead of guessing an anatomical waist.
        body_pixels = list(source_bbox)
    required = body_pixels if required is None else union(required, body_pixels)
    geometry['upper_body_box_source'] = body_pixels
    geometry['body_protection_source'] = 'upper_body_box' if upper_body_box is not None else 'complete-alpha-bounds'
    for box in protected_boxes or []:
        normalized_box(box, 'protected_boxes entry')
        values = pixels(box)
        padded = [max(0, values[0] - 2 * _margin_fraction), max(0, values[1] - 2 * _margin_fraction),
                  min(source.width, values[2] + 2 * _margin_fraction), min(source.height, values[3] + 2 * _margin_fraction)]
        required = padded if required is None else union(required, padded)
    if anchor is not None:
        normalized_point(anchor, 'anchor')
        ax, ay = anchor[0] * source.width, anchor[1] * source.height
        point_box = [max(0, ax - 8 * _margin_fraction / raster_scale[0]), max(0, ay - 8 * _margin_fraction / raster_scale[1]),
                     min(source.width, ax + 8 * _margin_fraction / raster_scale[0]), min(source.height, ay + 8 * _margin_fraction / raster_scale[1])]
        required = point_box if required is None else union(required, point_box)
    if required[1] > edge_bbox[1]:
        # An underestimated annotation must not introduce a new top cut.
        # This is read-only alpha evidence, not semantic head detection.
        geometry['mask_top_guard'] = {'source_y': edge_bbox[1], 'previous_required_y': required[1]}
        required = [required[0], edge_bbox[1], required[2], required[3]]
    geometry.update({'protected_boxes': protected_boxes or [], 'requested_anchor': anchor,
                     'required_region_source': required})
    if required is not None and (required[0] < 0 or required[1] < 0 or required[2] > source.width or
                                 required[3] > source.height or not feasible(crop_bounds(required))):
        if _margin_fraction:
            # Padding is preferred context, never a reason to cut or reject a
            # real head, body or prop that fits without that optional padding.
            return framing_candidates(source, mask, head_box, protected_boxes, anchor, upper_body_box,
                                      _margin_fraction=0, _fit_scale=_fit_scale,
                                      _relax_edges=_relax_edges)
        if _fit_scale is None:
            # Two output pixels cover integer resize/offset rounding. The same
            # source and mask transform is used; no generated subject is used.
            fit = min((PANEL[i] - 2) / (required[i + 2] - required[i]) for i in (0, 1))
            return framing_candidates(source, mask, head_box, protected_boxes, anchor, upper_body_box,
                                      _fit_scale=min(cover_scale, fit), _relax_edges=_relax_edges)
        opposite = any(source_edge_cuts[i] and source_edge_cuts[i + 2] and resized[i] < PANEL[i]
                       for i in (0, 1))
        raise RenderError('SOURCE_EDGE_CONFLICT' if opposite else 'ORIGINAL_LAYOUT_CONFLICT',
                          'Opposite source-edge cuts cannot both meet the canvas after the protected region is fitted.' if opposite else
                          'The protected source region and existing source-edge cuts cannot share a valid panel transform.',
                          'Preserve the head and check the protected regions on the original.', geometry)
    complete = source_bbox if required is None else union(source_bbox, required)
    bounds = crop_bounds(complete)
    body_crop = not feasible(bounds)
    if body_crop:
        bounds = crop_bounds(required)
    preferred = [(resized[0] - PANEL[0]) // 2,
                 resized[1] - PANEL[1] if touches_bottom else (resized[1] - PANEL[1]) // 2]
    if body_crop:
        # Favor useful headroom and torso, then try the two legal extremes.
        preferred[1] = round(required[1] * raster_scale[1] - 48)
    if _fit_scale is not None:
        for i in (0, 1):
            # Use all the available photo. If both edges are free, balance the
            # exposed paper margins. Keep one-sided subject cuts on the edge.
            delta = resized[i] - PANEL[i]
            low, high = bounds[i]
            low, high = max(low, min(0, delta)), min(high, max(0, delta))
            if low <= high:
                bounds[i] = (low, high)
            if delta < 0:
                if source_edge_cuts[i] != source_edge_cuts[i + 2]:
                    preferred[i] = 0 if source_edge_cuts[i] else delta
                else:
                    preferred[i] = delta // 2
    axes = [list(dict.fromkeys((max(low, min(high, wanted)), low, high)))
            for (low, high), wanted in zip(bounds, preferred)]
    offsets = [(x, y) for x in axes[0] for y in axes[1]]
    offsets.sort(key=lambda p: abs(p[0] - preferred[0]) + abs(p[1] - preferred[1]))
    frames = []
    for x, y in offsets:
        frame = {'uniform_scale': scale, 'raster_scale': raster_scale, 'resized': list(resized), 'crop_offset': [x, y],
                 'bottom_aligned': touches_bottom and y == resized[1] - PANEL[1],
                 'geometry': geometry, 'crop_candidates': len(offsets), 'body_crop': body_crop,
                 'layout_mode': 'full-bleed' if all(resized[i] >= PANEL[i] for i in (0, 1)) else 'paper-mat',
                 'photo_rect': [max(0, -x), max(0, -y), min(PANEL[0], resized[0] - x), min(PANEL[1], resized[1] - y)],
                 'source_edges': [edge_bbox[0] * raster_scale[0] <= x, edge_bbox[1] * raster_scale[1] <= y,
                                  edge_bbox[2] * raster_scale[0] >= x + PANEL[0], edge_bbox[3] * raster_scale[1] >= y + PANEL[1]]}
        if head_pixels is not None:
            box = [head_pixels[i] * raster_scale[i % 2] - (x, y)[i % 2] for i in range(4)]
            clearance = [box[0], box[1], PANEL[0] - box[2], PANEL[1] - box[3]]
            margins = [min(panel_margin, head_pixels[0] * raster_scale[0]),
                       min(panel_margin, head_pixels[1] * raster_scale[1]),
                       min(panel_margin, (source.width - head_pixels[2]) * raster_scale[0]),
                       min(panel_margin, (source.height - head_pixels[3]) * raster_scale[1])]
            frame['head_crop_check'] = {'head_box_source': head_pixels, 'head_box_panel': box,
                                       'head_inside': all(c >= m - 1e-8 for c, m in zip(clearance, margins)),
                                       'clearance_pixels': clearance, 'margin_pixels': min(margins), 'margins_pixels': margins}
        frame['upper_body_check'] = {'box_source': body_pixels,
                                    'box_panel': [body_pixels[i] * raster_scale[i % 2] - (x, y)[i % 2] for i in range(4)],
                                    'annotation_source': geometry['body_protection_source']}
        frames.append(frame)
    return frames


def prepare_subject(source, mask, framing=None):
    framing = dict(framing or framing_candidates(source, mask)[0])
    scale, resized = framing['uniform_scale'], tuple(framing['resized'])
    left, top = framing['crop_offset']
    rect = framing.get('photo_rect', [0, 0, *PANEL])
    crop = (left + rect[0], top + rect[1], left + rect[2], top + rect[3])
    photo = Image.new('RGBA', PANEL)
    alpha = Image.new('L', PANEL)
    photo.paste(source.convert('RGB').resize(resized, Image.Resampling.LANCZOS).crop(crop), tuple(rect[:2]))
    alpha.paste(mask.resize(resized, Image.Resampling.LANCZOS).crop(crop), tuple(rect[:2]))
    bbox = alpha.getbbox()
    if bbox is None or bbox[2] - bbox[0] < 90 or bbox[3] - bbox[1] < 180:
        raise RenderError('SUBJECT_TOO_SMALL', 'The subject is too small after the fixed panel crop.', 'Use a closer portrait with enough torso area for the English text.')
    canonical = photo.crop(bbox)
    canonical.putalpha(alpha.crop(bbox))
    # Keep all alpha in the canonical layer. Only cut classification ignores
    # near-transparent edge noise, including fringes from raster resampling.
    panel_edges = (0, 0, *PANEL)
    edge_bbox = _edge_evidence_bbox(alpha)
    visible_edges = [edge_bbox is not None and edge_bbox[i] == panel_edges[i] for i in range(4)]
    source_boundaries = (-left, -top, resized[0] - left, resized[1] - top)
    original_cuts = framing.get('geometry', {}).get('source_edge_cuts')
    if original_cuts is None:
        original_bbox = _edge_evidence_bbox(mask)
        original_cuts = [original_bbox is not None and original_bbox[i] == (0, 0, *source.size)[i]
                         for i in range(4)]
    framing['source_cut_edges'] = [visible_edges[i] and original_cuts[i] and
                                   source_boundaries[i] == panel_edges[i] for i in range(4)]
    framing['crop_cut_edges'] = [visible_edges[i] and
                                 (source_boundaries[i] < panel_edges[i] if i < 2 else
                                  source_boundaries[i] > panel_edges[i]) for i in range(4)]
    framing['source_edges'] = [original or cropped for original, cropped in
                               zip(framing['source_cut_edges'], framing['crop_cut_edges'])]
    return photo, alpha, canonical, bbox, framing


def mount_photo(photo, rect, texture, report):
    """Use the original photo unchanged, exposing paper only outside its rectangle."""
    x0, y0, x1, y1 = rect
    if not (0 <= x0 < x1 <= PANEL[0] and 0 <= y0 < y1 <= PANEL[1]):
        raise RenderError('INVALID_PHOTO_RECT', 'The photo rectangle is outside the upper panel.')
    uncovered = PANEL[0] * PANEL[1] - (x1 - x0) * (y1 - y0)
    if uncovered:
        # Rotate the physical stock to avoid repeating the same fibres below.
        mounted = texture.transpose(Image.Transpose.ROTATE_180).convert('RGBA')
        mounted.alpha_composite(photo)
    else:
        mounted = photo
    if (mounted.getchannel('A').getextrema() != (255, 255)
            or mounted.crop(rect).tobytes() != photo.crop(rect).tobytes()):
        raise RenderError('MOUNT_CHECK_FAILED', 'The upper panel has gaps or modified source pixels.')
    report['background'] = {'method': 'theme-paper' if uncovered else 'source-only',
                            'coverage_rect': list(rect), 'paper_pixels': uncovered,
                            'source_pixels_unchanged': True, 'image_generation_used': False}
    return mounted


def contour_points(alpha):
    # The exact outer boundary of the canonical alpha includes resampling fringes.
    # The connector gate protects those same pixels, so snap to that same boundary.
    binary = alpha.point(lambda p: 255 if p else 0)
    edge = ImageChops.subtract(binary, binary.filter(ImageFilter.MinFilter(3)))
    pixels = edge.load()
    box = edge.getbbox()
    if box is None:
        return []
    return [(x, y) for y in range(box[1], box[3]) for x in range(box[0], box[2]) if pixels[x, y]]


def choose_anchor(alpha, bbox, supplied=None):
    points = contour_points(alpha)
    if not points:
        raise RenderError('ANCHOR_UNAVAILABLE', 'The current crop has no visible subject contour.')
    if supplied is not None:
        chosen = min(points, key=lambda p: (p[0] - supplied[0]) ** 2 + (p[1] - supplied[1]) ** 2)
        distance = math.dist(chosen, supplied)
        if distance > 60:
            raise RenderError('ANCHOR_TOO_FAR', f'Anchor is {distance:.1f} panel pixels from the silhouette contour.', 'Place anchor on the intended visible contour tip in the source image.')
        return chosen, {'method': 'provided-point-snapped-to-contour', 'snap_distance': round(distance, 3)}
    h = bbox[3] - bbox[1]
    lower = [p for p in points if bbox[1] + h * .50 <= p[1] <= bbox[1] + h * .94 and 18 <= p[0] < 1182]
    if not lower:
        raise RenderError('ANCHOR_UNAVAILABLE', 'No lower contour point has enough canvas clearance.', 'Supply an anchor on a clear visible contour point.')
    # Prefer the side with more open space. Pick its contour extreme, then the lowest
    # near-extreme point, which is a deterministic outline tip, not a finger detector.
    side = 'left' if bbox[0] >= PANEL[0] - bbox[2] else 'right'
    extreme = min(p[0] for p in lower) if side == 'left' else max(p[0] for p in lower)
    near = [p for p in lower if abs(p[0] - extreme) <= 2]
    chosen = max(near, key=lambda p: p[1])
    return chosen, {'method': 'automatic-lower-contour-extreme', 'side': side, 'semantic_identity': 'unclassified contour tip; visually inspect'}


def anchor_candidates(alpha, bbox, supplied=None):
    """Keep explicit points fixed; try a small set of actual contour tips otherwise."""
    primary = choose_anchor(alpha, bbox, supplied)
    if supplied is not None:
        return [primary]
    choices, seen = [primary], {primary[0]}
    points = contour_points(alpha)
    height = bbox[3] - bbox[1]
    sides = [primary[1]['side'], 'right' if primary[1]['side'] == 'left' else 'left']
    # Keep successful lower-tip choices stable. A later upper-body band covers
    # real contour tips in short crops without inventing a connector path.
    bands = [(side, fraction) for side in sides for fraction in (.55, .72, .89)]
    bands.extend((side, .40) for side in sides)
    for side, fraction in bands:
        band = [p for p in points if bbox[1] + height * (fraction - .07) <= p[1] <= bbox[1] + height * (fraction + .07)
                and 18 <= p[0] < 1182]
        if not band:
            continue
        extreme = min(p[0] for p in band) if side == 'left' else max(p[0] for p in band)
        point = max((p for p in band if abs(p[0] - extreme) <= 2), key=lambda p: p[1])
        if point not in seen:
            seen.add(point)
            choices.append((point, {'method': 'automatic-contour-band-extreme', 'side': side,
                                     'height_fraction': fraction, 'semantic_identity': 'unclassified contour tip; visually inspect'}))
    return choices


def fallback_anchor_candidates(alpha, bbox):
    """Return at most four real low contour tips, excluding panel cut edges."""
    if alpha.getbbox() is None:
        return []
    points = contour_points(alpha)
    height = bbox[3] - bbox[1]
    choices, seen = [], set()
    for low, high in ((.96, .975), (.975, .99)):
        band = [p for p in points if bbox[1] + height * low <= p[1] < bbox[1] + height * high
                and 18 <= p[0] < 1182 and 2 <= p[1] < 798]
        if not band:
            continue
        for side in ('left', 'right'):
            extreme = min(p[0] for p in band) if side == 'left' else max(p[0] for p in band)
            point = max((p for p in band if abs(p[0] - extreme) <= 2), key=lambda p: p[1])
            if point not in seen:
                seen.add(point)
                choices.append((point, {'method': 'automatic-low-contour-band-extreme', 'side': side,
                                         'height_range': [low, high],
                                         'semantic_identity': 'unclassified contour tip; visually inspect'}))
    return choices


@lru_cache(maxsize=256)
def handtext(text, size, seed, angle=0, accent=ACCENT):
    rng = random.Random(f'{seed}:{text}:{size}')
    font = ImageFont.truetype(str(FONT), size)
    advances = [font.getlength(c) + size * .10 for c in text]
    result = Image.new('RGBA', (max(1, int(sum(advances) + size * 3)), size * 4))
    x = size
    for char, step in zip(text, advances):
        cell = Image.new('RGBA', (size * 3, size * 3))
        ImageDraw.Draw(cell).text((size, size), char, font=font, fill=accent, anchor='mm')
        cell = cell.rotate(rng.uniform(-2, 2), resample=Image.Resampling.BICUBIC)
        result.alpha_composite(cell, (int(x - size), int(size * .35 + rng.uniform(-1.3, 1.3))))
        x += step
    bounds = result.getbbox()
    if bounds is None:
        raise RenderError('EMPTY_TEXT', 'A text fragment contains no visible glyphs.')
    return result.crop(bounds).rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)


def english_layout(phrases, alpha, bbox, seed, accent=ACCENT, adaptive=False, below_y=None):
    interior = alpha.filter(ImageFilter.MinFilter(17 if not adaptive else 11))
    bh = bbox[3] - bbox[1]
    def phrase_image(text, size, wrapped):
        words = text.split()
        rows = [text]
        if wrapped and len(words) > 1:
            splits = [(' '.join(words[:i]), ' '.join(words[i:])) for i in range(1, len(words))]
            rows = list(min(splits, key=lambda pair: max(handtext(row,size,seed,accent=accent).width for row in pair)))
        cells = [handtext(row,size,seed,accent=accent) for row in rows]
        if len(cells) == 1:
            return cells[0], rows
        gap = max(6, round(size * .18))
        image = Image.new('RGBA',(max(cell.width for cell in cells),sum(cell.height for cell in cells)+gap))
        y = 0
        for cell in cells:
            image.alpha_composite(cell,((image.width-cell.width)//2,y))
            y += cell.height + gap
        return image, rows

    # Try readable lettering, then natural word wrapping, before a smaller
    # single-line fallback. The words and their ordering are never rewritten.
    modes = [(size, False) for size in (48, 44, 40, 36)]
    modes += [(size, True) for size in (48, 44, 40, 36)]
    modes += [(size, False) for size in (32, 28, 24)]
    if adaptive:
        # Adaptive stage only: smaller wrapped/single-line lettering so a
        # narrow or tightly framed silhouette still holds the same words.
        modes += [(size, True) for size in (32, 28, 24)] + [(size, False) for size in (22, 20)] + [(size, True) for size in (22, 20)]
    for size, wrapped in modes:
        blocks = [phrase_image(text,size,wrapped) for text in phrases]
        spacing = max(size * 2.5, bh * .10)
        fractions = (.30, .38, .24, .44) if wrapped else (.44, .50, .38, .56)
        if adaptive:
            fractions = fractions + ((.16, .52, .62, .10) if wrapped else (.30, .62, .24, .68, .16))
        starts = [int(bbox[1] + bh * fraction) for fraction in fractions]
        if adaptive and below_y is not None and below_y < bbox[3] - 60:
            # Prefer the torso below the annotated head for tight portraits.
            region = bbox[3] - below_y
            starts = [int(below_y + 12 + region * f) for f in (.02, .10, .20, .32)] + starts
        for first_y in dict.fromkeys(starts):
            placements = []
            next_y = first_y
            for index, (phrase, (im, rows)) in enumerate(zip(phrases, blocks)):
                y = round(next_y if wrapped else first_y + spacing * index)
                if y + im.height > min(bbox[3] - 20, 780):
                    break
                choices = []
                for x in range(max(18, bbox[0]), min(bbox[2] - im.width, 1182 - im.width) + 1, 6):
                    region = interior.crop((x, y, x + im.width, y + im.height))
                    if ImageChops.subtract(im.getchannel('A'), region).getextrema()[1] <= 20:
                        choices.append(x)
                if not choices:
                    break
                x = min(choices, key=lambda value: abs(value + im.width / 2 - (bbox[0] + bbox[2]) / 2))
                placements.append((im, (x, y), {'text': phrase, 'rendered_lines': rows, 'position': [x, y], 'font_size': size, 'inside_silhouette': True}))
                next_y = y + im.height + max(16, round(size * .7))
            if len(placements) == len(phrases):
                return placements
    raise RenderError('ENGLISH_DOES_NOT_FIT', 'English fragments do not fit inside the silhouette at the supported 24–48 px sizes.', 'Shorten the phrases in JSON while keeping their meaning. Do not change the photo or protections.')


def japanese_rows(text):
    """Keep explicit breaks; wrap a long unbroken phrase without changing text."""
    rows = [line for line in text.splitlines() if line.strip()]
    if len(rows) != 1 or len(rows[0]) <= 5:
        return rows
    value = rows[0]
    count = 2 if len(value) <= 8 else 3
    rows = []
    for remaining in range(count, 0, -1):
        length = math.ceil(len(value) / remaining)
        rows.append(value[:length])
        value = value[length:]
    return rows


@lru_cache(maxsize=96)
def japanese_block(text, size, seed, angle, accent=ACCENT):
    rows = [handtext(line, size, seed, accent=accent) for line in japanese_rows(text)]
    width, height = max(im.width for im in rows), sum(im.height for im in rows) + 20 * (len(rows) - 1)
    result = Image.new('RGBA', (width, height))
    y = 0
    for im in rows:
        result.alpha_composite(im, ((width - im.width) // 2, y))
        y += im.height + 20
    return result.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)


def japanese_layout(texts, size, lower_pos, canonical, seed, variant=0, accent=ACCENT, avoid=None, allow_same_side=False):
    lx, ly = lower_pos
    margin, clearance = 40, 32
    fractions = ((.54, .76), (.68, .48), (.42, .66))[variant]
    body = Image.new('L', CANVAS)
    body.paste(canonical.getchannel('A'), lower_pos)
    center = lx + canonical.width / 2

    def place_on_sides(sides):
        placements = []
        for index, (text, side) in enumerate(zip(texts, sides)):
            is_left = side == 'left'
            angle = (3 if is_left else -3) * (-1 if allow_same_side and index else 1)
            im = japanese_block(text, size, seed, angle, accent)
            cy = ly + canonical.height * fractions[index]
            preferred_y = max(835, min(1560 - im.height, round(cy - im.height / 2)))
            # Keep both modes beside the original contour. The fallback adds
            # only same-side placements; it never changes subject protection.
            ys = [preferred_y, round(ly + canonical.height * .12)]
            ys += [preferred_y + offset for offset in (-80, 80, -160, 160)]
            if avoid is not None or allow_same_side:
                ys += sorted(range(max(835, ly + 16), min(1560, ly + canonical.height) - im.height + 1, 24),
                             key=lambda y: abs(y - preferred_y))
            found = None
            for y in dict.fromkeys(ys):
                if y < max(835, ly) or y + im.height > min(1560, ly + canonical.height):
                    continue
                occupied = body.crop((0, y - 16, CANVAS[0], y + im.height + 16)).getbbox()
                if is_left:
                    low = margin
                    high = occupied[0] - clearance if occupied else center + im.width / 2 - 24
                else:
                    low = occupied[2] + clearance if occupied else center - im.width / 2 + 24
                    high = CANVAS[0] - margin
                if high - low < im.width:
                    continue
                near = round(high - im.width if is_left else low)
                xs = [near] if avoid is None else [near + (-1 if is_left else 1) * gap for gap in (0, 32, 64, 96, 128)]
                for x in xs:
                    if x < low or x + im.width > high:
                        continue
                    if avoid is not None and avoid.crop((x - 8, y - 8, x + im.width + 9, y + im.height + 9)).getbbox():
                        continue
                    if (is_left and x + im.width / 2 >= center) or (not is_left and x + im.width / 2 <= center):
                        continue
                    if any((record['side'] == side and not (y + im.height + 16 <= py or py + previous.height + 16 <= y)) or
                           not (x + im.width + 16 <= px or px + previous.width + 16 <= x or
                                y + im.height + 16 <= py or py + previous.height + 16 <= y)
                           for previous, (px, py), record in placements):
                        continue
                    found = (x, y)
                    break
                if found is not None:
                    break
            if found is None:
                return None
            x, y = found
            placements.append((im, (x, y), {'text': text, 'rendered_lines': japanese_rows(text), 'position': [x, y], 'font_size': size, 'rotation': angle, 'outside_subject_alpha': True, 'side': side}))
        return placements

    if not allow_same_side:
        return place_on_sides(('left', 'right'))
    # This phase runs only after all normal composition candidates fail.
    # Prefer the side with more room, with the same size and opposite tilts.
    sides = ('left', 'right') if lx >= CANVAS[0] - lx - canonical.width else ('right', 'left')
    for side in sides:
        placements = place_on_sides((side, side))
        if placements is not None:
            return placements
    return None


def protect(alpha, canonical, lower_pos, texts):
    mask = Image.new('L', CANVAS)
    mask.paste(alpha, (0, 0))
    mask.paste(canonical.getchannel('A'), lower_pos)
    draw = ImageDraw.Draw(mask)
    for im, (x, y), _ in texts:
        draw.rectangle((x - 8, y - 8, x + im.width + 8, y + im.height + 8), fill=255)
    return mask


def lower_positions(bbox, canonical, source_edges=None, head_check=None):
    """Prefer the source position; alternatives must improve left/right balance."""
    if source_edges is None:
        evidence = _edge_evidence_bbox(canonical.getchannel('A'))
        edges = [evidence is not None and evidence[i] + bbox[i % 2] == (0, 0, *PANEL)[i]
                 for i in range(4)]
    else:
        edges = source_edges
    # One translated cutout can meet opposite panel edges only when it spans
    # that panel dimension. Never let the second edge override the first.
    if ((edges[0] and edges[2] and canonical.width != PANEL[0]) or
            (edges[1] and edges[3] and canonical.height != PANEL[1])):
        return []
    margin_x = min(24, (CANVAS[0] - canonical.width) // 2)
    margin_y = min(24, (PANEL[1] - canonical.height) // 2)
    x_min, x_max = margin_x, CANVAS[0] - canonical.width - margin_x
    y_min = PANEL[1] if edges[1] else PANEL[1] + margin_y
    y_max = CANVAS[1] - canonical.height - (0 if edges[3] else margin_y)
    if edges[0]:
        x_min = x_max = 0
    if edges[2]:
        x_min = x_max = CANVAS[0] - canonical.width
    if edges[3]:
        # An existing photo-edge cut (for example a waist) must not float above
        # the paper's bottom edge. Complete subjects retain vertical freedom.
        y_min = y_max
    if edges[1]:
        y_max = y_min
    if head_check is not None:
        hx0, hy0, hx1, hy1 = head_check['head_box_panel']
        margins = head_check.get('margins_pixels', [head_check['margin_pixels']] * 4)
        x_min = max(x_min, math.ceil(bbox[0] - hx0 + margins[0] - 1e-8))
        x_max = min(x_max, math.floor(CANVAS[0] + bbox[0] - hx1 - margins[2] + 1e-8))
        y_min = max(y_min, math.ceil(PANEL[1] + bbox[1] - hy0 + margins[1] - 1e-8))
        y_max = min(y_max, math.floor(CANVAS[1] + bbox[1] - hy1 - margins[3] + 1e-8))
    if x_min > x_max or y_min > y_max:
        return []
    def axis(low, high, preferred):
        return list(dict.fromkeys((max(low, min(high, preferred)), round((low + high) / 2),
                                   low, high, round(low * .75 + high * .25))))
    xs = list(dict.fromkeys(max(x_min, min(x_max, x)) for x in
                           (bbox[0], bbox[0] - 120, bbox[0] + 120,
                            round((x_min + x_max) / 2), round(x_min * .75 + x_max * .25))))
    original_x = max(x_min, min(x_max, bbox[0]))
    def side_imbalance(x):
        return abs(x - (CANVAS[0] - x - canonical.width))
    xs = [x for x in xs if x == original_x or side_imbalance(x) < side_imbalance(original_x)]
    ys = axis(y_min, y_max, bbox[1] + PANEL[1])
    positions = [(x, y) for x in xs for y in ys]
    positions.sort(key=lambda p: abs(p[0] - bbox[0]) + abs(p[1] - bbox[1] - PANEL[1]))
    return positions


def choose_layout(config, alpha, canonical, bbox, anchor, english, report, accent=ACCENT, source_edges=None, head_check=None, allow_same_side=False, route_cache=None, extended_budget=False):
    connector.load_python_image_backend()
    try:
        templates = connector.load_templates(TEMPLATES)
    except (OSError, TypeError, KeyError, AttributeError, ValueError) as exc:
        raise RenderError('ASSET_INVALID', f'The connector template library cannot be parsed: {exc}', 'Restore assets/connectors/templates.json from the original package.') from exc
    attempts = []
    routes_without_japanese = {} if route_cache is None else route_cache
    local_routing_count = 0
    routing_limit = min(128 if extended_budget else 96, report.get('routing_attempt_limit', 96))
    # Every crop, anchor and placement shares the same request-wide budget.
    positions = lower_positions(bbox, canonical, source_edges, head_check)
    # Exhaust lettering options at the source position before translating the
    # subject. A safe red line alone must not take priority over composition.
    trials = ((size, lower, variant)
              for lower in positions
              for size in (40, 36, 32, 28)
              for variant in range(3))
    for size, lower, variant in trials:
        end = (anchor[0] + lower[0] - bbox[0], anchor[1] + lower[1] - bbox[1])
        if lower not in routes_without_japanese:
            if allow_same_side:
                # A fallback may use only positions that already have a body
                # route from the normal phase. It cannot expand the search.
                continue
            if local_routing_count >= 96 or report.get('routing_attempt_count', 0) >= routing_limit:
                report.setdefault('layout_attempts', []).extend(attempts)
                raise RenderError('NO_SAFE_LAYOUT', 'The bounded layout search did not find a safe original-template route.',
                                  'Stop this render. Report the constraint; do not modify the source, mask, templates or random seed.')
            routes_without_japanese[lower] = None
            local_routing_count += 1
            report['routing_attempt_count'] = report.get('routing_attempt_count', 0) + 1
            try:
                body_mask = protect(alpha, canonical, lower, english)
                route = connector.choose_safe_candidate(templates, anchor, end, CANVAS, 6.24, body_mask, config['seed'])
                stroke = connector.render_mask(route['points'], CANVAS, 6.24, 6, route['texture_seed'], .58)
                routes_without_japanese[lower] = route, stroke
            except ValueError as exc:
                if not str(exc).startswith('NO_SAFE_CONNECTOR'):
                    raise
                attempts.append({'lower_position': list(lower), 'result': 'no-safe-body-connector'})
        saved_route = routes_without_japanese[lower]
        # Japanese protection only adds obstacles. If no authored route can
        # avoid the complete subjects and English, lettering cannot fix it.
        if saved_route is None:
            continue
        lettering_options = {'allow_same_side': True} if allow_same_side else {}
        japanese = japanese_layout(config['japanese'], size, lower, canonical, config['seed'], variant, accent, **lettering_options)
        if (japanese is not None and local_routing_count < 96 and
                report.get('routing_attempt_count', 0) < routing_limit):
            report['routing_attempt_count'] = report.get('routing_attempt_count', 0) + 1
            local_routing_count += 1
            protected = protect(alpha, canonical, lower, english + japanese)
            try:
                candidate = connector.choose_safe_candidate(templates, anchor, end, CANVAS, 6.24, protected, config['seed'])
                attempts.append({'lower_position': list(lower), 'japanese_font_size': size, 'variant': variant, 'result': 'passed'})
                report.setdefault('layout_attempts', []).extend(attempts)
                report['japanese_layout_mode'] = 'same-side-staggered' if allow_same_side else 'opposite-sides'
                report['fallback_reason'] = 'opposite-side-space-exhausted' if allow_same_side else None
                return lower, japanese, protected, end, candidate
            except ValueError as exc:
                if not str(exc).startswith('NO_SAFE_CONNECTOR'):
                    raise
                attempts.append({'lower_position': list(lower), 'japanese_font_size': size, 'variant': variant, 'result': 'no-safe-connector'})
        # Reuse the prechecked route and move text to avoid its actual pixels.
        # A cached route costs no further routing attempt, even at the limit.
        if saved_route is not None:
            route, stroke = saved_route
            moved_text = japanese_layout(config['japanese'], size, lower, canonical, config['seed'], variant, accent, avoid=stroke, **lettering_options)
            if moved_text is not None:
                final_mask = protect(alpha, canonical, lower, english + moved_text)
                if connector.validate_rendered_mask(stroke, final_mask, anchor, end, route['contact_radius']) == 0:
                    attempts.append({'lower_position': list(lower), 'japanese_font_size': size, 'variant': variant, 'result': 'passed-route-then-text'})
                    report.setdefault('layout_attempts', []).extend(attempts)
                    report['japanese_layout_mode'] = 'same-side-staggered' if allow_same_side else 'opposite-sides'
                    report['fallback_reason'] = 'opposite-side-space-exhausted' if allow_same_side else None
                    return lower, moved_text, final_mask, end, route
    report.setdefault('layout_attempts', []).extend(attempts)
    raise RenderError('NO_SAFE_LAYOUT', 'No bounded layout satisfied subject, lettering, border and connector protection.',
                      'Stop this render. Report the constraint without retries, source padding or mask changes.')


def _solve_strict_composition(config, source, mask, report, accent):
    frames = framing_candidates(source, mask, config.get('head_box'), config.get('protected_boxes'),
                                config.get('anchor'), config.get('upper_body_box'))
    report['framing_attempts'] = []
    report['routing_attempt_limit'] = 96
    last_error = None
    had_route_failure = False
    deferred = []
    for frame in frames:
        supplied = None
        try:
            photo, alpha, canonical, bbox, transform = prepare_subject(source, mask, frame)
            if 'anchor' in config:
                supplied = tuple(min(source.size[i] - 1, config['anchor'][i] * source.size[i]) *
                                 transform['raster_scale'][i] - transform['crop_offset'][i] for i in (0, 1))
            english = english_layout(config['english'], alpha, bbox, config['seed'], accent)
            choices = anchor_candidates(alpha, bbox, supplied)
            # The same protected source region must remain visible below too.
            required = transform['geometry']['required_region_source']
            placement_check = {'head_box_panel': [required[i] * transform['raster_scale'][i % 2] - transform['crop_offset'][i % 2] for i in range(4)], 'margin_pixels': 0}
            for anchor, anchor_record in choices:
                if supplied is not None:
                    anchor_record.update({'requested_source_normalized': config['anchor'],
                                          'requested_panel_point': list(supplied)})
                route_cache = {}
                try:
                    lower, japanese, protected, end, candidate = choose_layout(config, alpha, canonical, bbox, anchor, english, report, accent, transform['source_edges'], placement_check, route_cache=route_cache)
                    report['framing_attempts'].append({'layout_mode': frame['layout_mode'], 'crop_offset': frame['crop_offset'], 'anchor': list(anchor), 'result': 'passed'})
                    return photo, alpha, canonical, bbox, transform, anchor, anchor_record, english, lower, japanese, protected, end, candidate
                except RenderError as exc:
                    if exc.code != 'NO_SAFE_LAYOUT':
                        raise
                    had_route_failure = True
                    last_error = exc
                    if any(route is not None for route in route_cache.values()):
                        deferred.append((photo, alpha, canonical, bbox, transform, anchor, anchor_record,
                                         english, placement_check, frame, route_cache))
                    report.setdefault('anchor_attempts', []).append({'crop_offset': frame['crop_offset'], 'anchor': list(anchor), 'result': exc.code})
                    if report.get('routing_attempt_count', 0) >= report['routing_attempt_limit']:
                        break
            raise last_error
        except RenderError as exc:
            if exc.code not in ('ENGLISH_DOES_NOT_FIT', 'NO_SAFE_LAYOUT', 'ANCHOR_UNAVAILABLE', 'SUBJECT_TOO_SMALL'):
                raise
            last_error = exc
            report['framing_attempts'].append({'layout_mode': frame['layout_mode'], 'crop_offset': frame['crop_offset'], 'result': exc.code})
            if report.get('routing_attempt_count', 0) >= report['routing_attempt_limit']:
                break
    # Exhaust normal left/right compositions globally before considering a
    # same-side exception. Reuse their body-safe routes and the same 96 budget.
    for photo, alpha, canonical, bbox, transform, anchor, anchor_record, english, placement_check, frame, route_cache in deferred:
        try:
            lower, japanese, protected, end, candidate = choose_layout(
                config, alpha, canonical, bbox, anchor, english, report, accent,
                transform['source_edges'], placement_check, allow_same_side=True, route_cache=route_cache)
            report['framing_attempts'].append({'layout_mode': frame['layout_mode'], 'crop_offset': frame['crop_offset'],
                                              'anchor': list(anchor), 'result': 'passed',
                                              'japanese_layout_mode': 'same-side-staggered'})
            return photo, alpha, canonical, bbox, transform, anchor, anchor_record, english, lower, japanese, protected, end, candidate
        except RenderError as exc:
            if exc.code != 'NO_SAFE_LAYOUT':
                raise
            last_error = exc
            report.setdefault('anchor_attempts', []).append({'crop_offset': frame['crop_offset'], 'anchor': list(anchor),
                                                            'result': exc.code, 'japanese_layout_mode': 'same-side-staggered'})
    if 'anchor' not in config and had_route_failure:
        return _solve_low_contour_fallback(config, source, mask, frames, report, accent, last_error)
    raise last_error


def _solve_low_contour_fallback(config, source, mask, frames, report, accent, last_error):
    previous = report.get('routing_attempt_count', 0)
    fallback = {'triggered': True, 'previous_stage_routing_attempts': previous,
                'additional_routing_attempt_limit': 32, 'additional_routing_attempts': 0}
    report['low_contour_fallback'] = fallback
    report['routing_attempt_limit'] = min(128, previous + 32)
    try:
        for frame in frames:
            try:
                photo, alpha, canonical, bbox, transform = prepare_subject(source, mask, frame)
                english = english_layout(config['english'], alpha, bbox, config['seed'], accent)
                required = transform['geometry']['required_region_source']
                placement_check = {'head_box_panel': [required[i] * transform['raster_scale'][i % 2] - transform['crop_offset'][i % 2] for i in range(4)], 'margin_pixels': 0}
                for anchor, anchor_record in fallback_anchor_candidates(alpha, bbox):
                    try:
                        lower, japanese, protected, end, candidate = choose_layout(
                            config, alpha, canonical, bbox, anchor, english, report, accent,
                            transform['source_edges'], placement_check, extended_budget=True)
                        report['framing_attempts'].append({'layout_mode': frame['layout_mode'], 'crop_offset': frame['crop_offset'],
                                                          'anchor': list(anchor), 'result': 'passed', 'stage': 'low-contour-fallback'})
                        return photo, alpha, canonical, bbox, transform, anchor, anchor_record, english, lower, japanese, protected, end, candidate
                    except RenderError as exc:
                        if exc.code != 'NO_SAFE_LAYOUT':
                            raise
                        last_error = exc
                        report.setdefault('anchor_attempts', []).append({'crop_offset': frame['crop_offset'], 'anchor': list(anchor),
                                                                        'result': exc.code, 'stage': 'low-contour-fallback'})
                    if report.get('routing_attempt_count', 0) >= report['routing_attempt_limit']:
                        break
                raise last_error
            except RenderError as exc:
                if exc.code not in ('ENGLISH_DOES_NOT_FIT', 'NO_SAFE_LAYOUT', 'ANCHOR_UNAVAILABLE', 'SUBJECT_TOO_SMALL'):
                    raise
                last_error = exc
                report['framing_attempts'].append({'layout_mode': frame['layout_mode'], 'crop_offset': frame['crop_offset'],
                                                  'result': exc.code, 'stage': 'low-contour-fallback'})
            if report.get('routing_attempt_count', 0) >= report['routing_attempt_limit']:
                break
        raise last_error
    finally:
        fallback['additional_routing_attempts'] = report.get('routing_attempt_count', 0) - previous


# ---------------------------------------------------------------------------
# Adaptive stage
#
# Runs only after the classic strict search above cannot place the photo
# (frame-filling subjects, opposite source cuts, tight selfies, tiny subjects
# or no route for the red line). It keeps the classic 1200x1600 two-panel
# design, the original subject pixels, paper, font and authored connector
# templates, and relaxes only these rules, in this order:
#   1. upper framing may crop the protected body below the annotated head
#      (head always kept complete), so the original photo can stay full-bleed;
#   2. the lower cutout may be uniformly scaled down (same alpha, same pixels)
#      to make room for Japanese lettering and the red line;
#   3. the red line may cross the white upper silhouette, never the head,
#      the lettering or the lower photo cutout;
#   4. as a last resort the photo is fitted inside the panel with source cuts
#      that do not meet the canvas, showing the original paper in the margins.
# A floating lower cut edge is softened with a short alpha fade.
# ---------------------------------------------------------------------------

ADAPTIVE_TRIGGERS = ('NO_SAFE_LAYOUT', 'ORIGINAL_LAYOUT_CONFLICT', 'SOURCE_EDGE_CONFLICT',
                     'ENGLISH_DOES_NOT_FIT', 'ANCHOR_UNAVAILABLE', 'SUBJECT_TOO_SMALL')
ADAPTIVE_BODY_FRACTIONS = (1.0, .84, .70, .58, .48, .40)
ADAPTIVE_LOWER_RATIOS = (1.0, .86, .76, .66, .58)
ADAPTIVE_FRAME_LIMIT = 10
ADAPTIVE_ROUTE_LIMIT = 260


def _adaptive_frames(config, source, mask):
    width, height = source.size
    subject = mask.getbbox()
    head = config.get('head_box')
    if head is not None:
        region = (math.floor(head[0] * width), math.floor(head[1] * height),
                  math.ceil(head[2] * width), math.ceil(head[3] * height))
        if mask.crop(region).getbbox() is None:
            head = None
    body = config.get('upper_body_box') or [subject[0] / width, subject[1] / height,
                                            subject[2] / width, subject[3] / height]
    if head is not None:
        body = [min(body[0], head[0]), min(body[1], head[1]), max(body[2], head[2]), max(body[3], head[3])]
    entries, seen = [], set()

    def add(frames, fraction, box, relaxed, zoom=False):
        for frame in frames[:4]:
            key = (frame['layout_mode'], round(frame['uniform_scale'], 6), tuple(frame['crop_offset']))
            if key in seen:
                continue
            seen.add(key)
            frame = dict(frame)
            frame['adaptive'] = {'body_fraction': fraction, 'upper_body_box_used': [round(v, 4) for v in box],
                                 'relaxed_edges': relaxed, 'zoomed_in': zoom}
            entries.append(frame)

    for relaxed in (False, True):
        for fraction in ADAPTIVE_BODY_FRACTIONS:
            bottom = body[1] + (body[3] - body[1]) * fraction
            if head is not None:
                bottom = max(bottom, min(body[3], head[3] + (head[3] - head[1]) * .12))
            box = [body[0], body[1], body[2], min(1.0, bottom)]
            if box[3] <= box[1]:
                continue
            try:
                frames = framing_candidates(source, mask, head, config.get('protected_boxes'), config.get('anchor'), box,
                                            _relax_edges=relaxed)
            except RenderError as exc:
                if exc.code in ('SOURCE_EDGE_CONFLICT', 'ORIGINAL_LAYOUT_CONFLICT'):
                    continue
                raise
            add(frames, fraction, box, relaxed)
    # A distant, small subject is enlarged with the same uniform transform.
    cover = max(PANEL[0] / width, PANEL[1] / height)
    subject_height = (subject[3] - subject[1]) * cover
    if subject_height < 420 or (subject[2] - subject[0]) * cover < 200:
        subject_width = (subject[2] - subject[0]) * cover
        factor = max(1.25, 600 / max(1, subject_height))
        factor = min(factor, 12.0, 760 / max(1, subject_height), 1000 / max(1, subject_width))
        zoom = cover * max(1.0, factor)
        try:
            add(framing_candidates(source, mask, head, config.get('protected_boxes'), config.get('anchor'),
                                   config.get('upper_body_box'), _fit_scale=zoom), 1.0, body, False, True)
        except RenderError as exc:
            if exc.code not in ('SOURCE_EDGE_CONFLICT', 'ORIGINAL_LAYOUT_CONFLICT'):
                raise
    def full_bleed(frame):
        return frame['photo_rect'] == [0, 0, *PANEL]

    def coverage(frame):
        rect = frame['photo_rect']
        return (rect[2] - rect[0]) * (rect[3] - rect[1])
    # Prefer full-bleed frames, then the smallest exposed paper area.
    entries.sort(key=lambda frame: (not full_bleed(frame), frame['adaptive']['relaxed_edges'], -coverage(frame)))
    return entries


def _adaptive_anchor_candidates(alpha, bbox, supplied, guard_box):
    if supplied is not None:
        return [choose_anchor(alpha, bbox, supplied)]
    points = contour_points(alpha)

    def free(point):
        x, y = point
        if not (18 <= x < PANEL[0] - 18 and 8 <= y <= PANEL[1] - 8):
            return False
        return guard_box is None or not (guard_box[0] <= x <= guard_box[2] and guard_box[1] <= y <= guard_box[3])

    points = [p for p in points if free(p)]
    if not points:
        return []
    height = bbox[3] - bbox[1]
    sides = ['left', 'right'] if bbox[0] >= PANEL[0] - bbox[2] else ['right', 'left']
    choices, seen = [], set()
    for fraction in (.62, .74, .50, .86, .40, .30, .94, .22):
        for side in sides:
            band = [p for p in points if abs(p[1] - (bbox[1] + height * fraction)) <= height * .06]
            if not band:
                continue
            extreme = min(p[0] for p in band) if side == 'left' else max(p[0] for p in band)
            point = max((p for p in band if abs(p[0] - extreme) <= 2), key=lambda p: p[1])
            if point not in seen:
                seen.add(point)
                choices.append((point, {'method': 'adaptive-contour-band-extreme', 'side': side, 'height_fraction': fraction,
                                        'semantic_identity': 'unclassified contour tip; visually inspect'}))
    return choices[:12]


def _adaptive_lower_positions(bbox, layer, edges):
    w, h = layer.size
    margin = 24
    if edges[3] or h >= PANEL[1]:
        ys = [CANVAS[1] - h]
    elif edges[1]:
        ys = [PANEL[1]]
    else:
        ys = [CANVAS[1] - h - min(margin, (PANEL[1] - h) // 2), PANEL[1] + (PANEL[1] - h) // 2]
    if w >= CANVAS[0]:
        xs = [0]
    elif edges[0] and edges[2]:
        xs = [(CANVAS[0] - w) // 2]
    elif edges[0]:
        xs = [0]
    elif edges[2]:
        xs = [CANVAS[0] - w]
    else:
        pad = min(margin, (CANVAS[0] - w) // 2)
        low, high = pad, CANVAS[0] - w - pad
        original = max(low, min(high, bbox[0]))
        xs = [original, (CANVAS[0] - w) // 2, max(low, original - 160), min(high, original + 160)]
    ys = [max(PANEL[1], min(CANVAS[1] - h, y)) for y in ys]
    return list(dict.fromkeys((x, y) for y in ys for x in xs))[:4]


def _feather_floating_cuts(layer, edges, position):
    """Soften a photo cut that cannot meet the canvas edge after scaling."""
    w, h = layer.size
    x, y = position
    floating = [edges[0] and x > 3, edges[1] and y > PANEL[1] + 3,
                edges[2] and x + w < CANVAS[0] - 3, edges[3] and y + h < CANVAS[1] - 3]
    if not any(floating):
        return layer, floating
    fade_x = max(12, min(56, round(w * .07)))
    fade_y = max(12, min(56, round(h * .07)))

    def profile(length, fade, start, end):
        values = []
        for i in range(length):
            value = 1.0
            if start and i < fade:
                value = min(value, (i + 1) / fade)
            if end and i >= length - fade:
                value = min(value, (length - i) / fade)
            values.append(round(255 * value * value))
        return values

    horizontal = Image.new('L', (w, 1))
    horizontal.putdata(profile(w, fade_x, floating[0], floating[2]))
    vertical = Image.new('L', (1, h))
    vertical.putdata(profile(h, fade_y, floating[1], floating[3]))
    ramp = ImageChops.darker(horizontal.resize((w, h), Image.Resampling.NEAREST),
                             vertical.resize((w, h), Image.Resampling.NEAREST))
    result = layer.copy()
    result.putalpha(ImageChops.multiply(layer.getchannel('A'), ramp))
    return result, floating


def _adaptive_japanese(config, layer, position, accent, avoid=None):
    for size in (40, 36, 32, 28, 24):
        for same_side in (False, True):
            for variant in range(3):
                options = {'allow_same_side': True} if same_side else {}
                placed = japanese_layout(config['japanese'], size, position, layer, config['seed'], variant, accent,
                                         avoid=avoid, **options)
                if placed is not None:
                    return placed, ('same-side-staggered' if same_side else 'opposite-sides')
    return None, None


def _text_mask(base, texts):
    mask = base.copy()
    draw = ImageDraw.Draw(mask)
    for im, (x, y), _ in texts:
        draw.rectangle((x - 8, y - 8, x + im.width + 8, y + im.height + 8), fill=255)
    return mask


def _bottom_gap(alpha):
    """Widest run of clear pixels where the upper panel meets the paper."""
    row = list(alpha.crop((0, PANEL[1] - 3, PANEL[0], PANEL[1])).point(lambda v: 255 if v else 0)
               .resize((PANEL[0], 1), Image.Resampling.BOX).getdata())
    best = run = 0
    for x, value in enumerate(row):
        run = run + 1 if (value == 0 and 18 <= x < PANEL[0] - 18) else 0
        best = max(best, run)
    return best


def _adaptive_layout_for_frame(config, source, mask, frame, report, accent, templates, info):
    photo, alpha, canonical, bbox, transform = prepare_subject(source, mask, frame)
    head_panel = transform.get('head_crop_check', {}).get('head_box_panel')
    english = english_layout(config['english'], alpha, bbox, config['seed'], accent, adaptive=True,
                             below_y=head_panel[3] if head_panel else None)
    supplied = None
    if 'anchor' in config:
        supplied = tuple(min(source.size[i] - 1, config['anchor'][i] * source.size[i]) *
                         transform['raster_scale'][i] - transform['crop_offset'][i] for i in (0, 1))
    if head_panel:
        guard_box = [head_panel[0] - 24, head_panel[1] - 24, head_panel[2] + 24, head_panel[3] + 24]
    else:
        guard_box = [bbox[0], bbox[1], bbox[2], bbox[1] + (bbox[3] - bbox[1]) * .35]
    guard = Image.new('L', PANEL)
    ImageDraw.Draw(guard).rectangle([round(v) for v in guard_box], fill=255)
    relaxed_upper = ImageChops.multiply(alpha, guard)
    strict_anchors = anchor_candidates(alpha, bbox, supplied) if supplied is not None else None
    anchors = _adaptive_anchor_candidates(alpha, bbox, supplied, None if supplied is not None else guard_box)
    if strict_anchors:
        anchors = strict_anchors
    if not anchors:
        raise RenderError('ANCHOR_UNAVAILABLE', 'No usable contour point outside the head and canvas border.')
    modes = []
    if _bottom_gap(alpha) >= 28:
        modes.append(('avoid-silhouette', alpha))
    modes.append(('may-cross-silhouette-below-head', relaxed_upper))
    frame_record = {'layout_mode': frame['layout_mode'], 'crop_offset': frame['crop_offset'],
                    'uniform_scale': frame['uniform_scale'], **frame.get('adaptive', {}), 'result': None}
    info['frames_tried'].append(frame_record)
    edges = list(transform['source_edges'])
    # A source cut that ends inside the panel (fitted photo) is still a cut.
    original_cuts = transform.get('geometry', {}).get('source_edge_cuts') or [False] * 4
    rect = transform['photo_rect']
    for i in range(4):
        if original_cuts[i] and abs(bbox[i] - rect[i]) <= 1:
            edges[i] = True
    for mode_name, upper_mask in modes:
        for ratio in ADAPTIVE_LOWER_RATIOS:
            if ratio == 1:
                base_layer = canonical
            else:
                size = (max(1, round(canonical.width * ratio)), max(1, round(canonical.height * ratio)))
                base_layer = canonical.resize(size, Image.Resampling.LANCZOS)
            real_ratio = (base_layer.width / canonical.width, base_layer.height / canonical.height)
            for position in _adaptive_lower_positions(bbox, base_layer, edges):
                layer, floating = _feather_floating_cuts(base_layer, edges, position)
                lower_points = None
                base = Image.new('L', CANVAS)
                base.paste(upper_mask, (0, 0))
                base.paste(layer.getchannel('A'), position)
                body_and_english = _text_mask(base, english)
                for anchor, anchor_record in anchors:
                    mapped = (position[0] + (anchor[0] - bbox[0]) * real_ratio[0],
                              position[1] + (anchor[1] - bbox[1]) * real_ratio[1])
                    if lower_points is None:
                        lower_points = [(x + position[0], y + position[1]) for x, y in contour_points(layer.getchannel('A'))]
                        lower_points = [p for p in lower_points if 12 <= p[0] < CANVAS[0] - 12 and PANEL[1] + 8 <= p[1] < CANVAS[1] - 8]
                    if not lower_points:
                        break
                    end = min(lower_points, key=lambda p: (p[0] - mapped[0]) ** 2 + (p[1] - mapped[1]) ** 2)
                    if math.dist(end, mapped) > 10:
                        continue
                    for order in ('route-then-text', 'text-then-route'):
                        if info['route_attempts'] >= ADAPTIVE_ROUTE_LIMIT:
                            frame_record['result'] = 'route-budget-exhausted'
                            raise RenderError('NO_SAFE_LAYOUT', 'The adaptive layout search exhausted its bounded route budget.',
                                              'Report the limit; do not change the photo, mask or code.')
                        info['route_attempts'] += 1
                        try:
                            if order == 'route-then-text':
                                route = connector.choose_safe_candidate(templates, anchor, end, CANVAS, 6.24, body_and_english, config['seed'])
                                stroke = connector.render_mask(route['points'], CANVAS, 6.24, 6, route['texture_seed'], .58)
                                japanese, jp_mode = _adaptive_japanese(config, layer, position, accent, avoid=stroke)
                                if japanese is None:
                                    continue
                                protected = _text_mask(base, english + japanese)
                                if connector.validate_rendered_mask(stroke, protected, anchor, end, route['contact_radius']):
                                    continue
                            else:
                                japanese, jp_mode = _adaptive_japanese(config, layer, position, accent)
                                if japanese is None:
                                    continue
                                protected = _text_mask(base, english + japanese)
                                route = connector.choose_safe_candidate(templates, anchor, end, CANVAS, 6.24, protected, config['seed'])
                        except ValueError as exc:
                            if not str(exc).startswith('NO_SAFE_CONNECTOR'):
                                raise
                            continue
                        frame_record['result'] = 'passed'
                        info.update({'connector_protection': mode_name, 'lower_scale_ratio': round(real_ratio[0], 4),
                                     'floating_cut_edges_feathered': floating, 'layout_order': order,
                                     'body_fraction': frame.get('adaptive', {}).get('body_fraction'),
                                     'relaxed_edges': frame.get('adaptive', {}).get('relaxed_edges'),
                                     'upper_body_box_used': frame.get('adaptive', {}).get('upper_body_box_used')})
                        report['japanese_layout_mode'] = jp_mode
                        report['fallback_reason'] = 'adaptive-layout'
                        transform = dict(transform)
                        kind = 'full-bleed' if transform['photo_rect'] == [0, 0, *PANEL] else 'paper-mat'
                        if frame.get('adaptive', {}).get('zoomed_in'):
                            kind = 'zoom-' + kind
                        transform['layout_mode'] = 'adaptive-' + kind
                        return (photo, alpha, canonical, bbox, transform, anchor, dict(anchor_record), english,
                                position, japanese, protected, end, route, layer, real_ratio[0])
    frame_record['result'] = 'no-safe-layout'
    raise RenderError('NO_SAFE_LAYOUT', 'No adaptive layout satisfied lettering and connector protection for this frame.')


def _solve_adaptive_composition(config, source, mask, report, accent, strict_error):
    info = {'used': True, 'trigger': strict_error.code, 'trigger_message': strict_error.message,
            'route_attempt_limit': ADAPTIVE_ROUTE_LIMIT, 'route_attempts': 0, 'frames_tried': []}
    report['adaptive'] = info
    connector.load_python_image_backend()
    try:
        templates = connector.load_templates(TEMPLATES)
    except (OSError, TypeError, KeyError, AttributeError, ValueError) as exc:
        raise RenderError('ASSET_INVALID', f'The connector template library cannot be parsed: {exc}', 'Restore assets/connectors/templates.json from the original package.') from exc
    frames = _adaptive_frames(config, source, mask)
    info['frame_candidates'] = len(frames)
    last_error = strict_error
    for frame in frames[:ADAPTIVE_FRAME_LIMIT]:
        try:
            return _adaptive_layout_for_frame(config, source, mask, frame, report, accent, templates, info)
        except RenderError as exc:
            if exc.code not in ADAPTIVE_TRIGGERS:
                raise
            last_error = exc
            if info['route_attempts'] >= ADAPTIVE_ROUTE_LIMIT:
                break
    raise RenderError('NO_SAFE_LAYOUT', 'Neither the classic nor the adaptive bounded layout search found a safe composition.',
                      'Report the measured limit with error.details; do not ask for another photo before checking the annotations and mask.',
                      {'strict_error': strict_error.code, 'last_adaptive_error': last_error.code,
                       'adaptive_route_attempts': info['route_attempts'], 'adaptive_frames': len(frames)})


def solve_composition(config, source, mask, report, accent):
    """Classic strict layout first; the adaptive stage only when it fails."""
    try:
        result = _solve_strict_composition(config, source, mask, report, accent)
    except RenderError as exc:
        if exc.code not in ADAPTIVE_TRIGGERS:
            raise
        return _solve_adaptive_composition(config, source, mask, report, accent, exc)
    report['adaptive'] = {'used': False}
    return (*result, result[2], 1.0)


def render(config, out, report):
    work, outputs = out / 'work', out / 'outputs'
    work.mkdir(parents=True, exist_ok=True)
    outputs.mkdir(parents=True, exist_ok=True)
    final = outputs / 'final.png'
    for asset in (FONT, PAPER, TEMPLATES):
        if not asset.is_file():
            raise RenderError('ASSET_MISSING', str(asset), 'Restore the bundled original asset.')
    report['assets'] = {str(asset.relative_to(ROOT)): sha256(asset) for asset in (FONT, PAPER, TEMPLATES)}
    check_glyphs(config['english'] + config['japanese'])
    report['glyph_coverage'] = 'passed'
    try:
        with Image.open(config['source']) as im:
            source = ImageOps.exif_transpose(im).convert('RGB')
    except OSError as exc:
        raise RenderError('SOURCE_UNREADABLE', str(exc)) from exc
    report['source'] = {'path': str(config['source']), 'sha256': sha256(config['source']), 'oriented_size': list(source.size)}
    mask, segmentation = get_mask(config, source)
    report['segmentation'] = segmentation
    mask.save(work / 'source-mask.png')
    palette = derive_palette(source, mask, config.get('theme'))
    for field in ('accent', 'silhouette', 'glow'):
        if field in config:
            palette[field] = config[field]
            palette['metadata'][field + '_source'] = 'provided-reference-color'
    if 'accent' in config:
        palette['metadata']['theme_accent_contrast'] = round(
            palette_contrast(paper.parse_color(palette['theme']), paper.parse_color(palette['accent'])), 3)
    report['palette'] = palette
    (photo, alpha, canonical, bbox, transform, anchor, anchor_record, english, lower, japanese, protected, end, candidate,
     lower_layer, lower_ratio) = solve_composition(config, source, mask, report, palette['accent'])

    def to_lower(box):
        # Same canonical subject, translated and (adaptive stage only) uniformly scaled.
        ratios = (lower_layer.width / canonical.width, lower_layer.height / canonical.height)
        return [(box[i] - bbox[i % 2]) * ratios[i % 2] + lower[i % 2] for i in range(4)]
    canonical.save(work / 'canonical-subject.png')
    alpha.save(work / 'upper-alpha.png')
    report['transform'] = transform
    if 'head_crop_check' in transform:
        check = transform['head_crop_check']
        lower_box = to_lower(check['head_box_panel'])
        clearance = [lower_box[0], lower_box[1] - PANEL[1], CANVAS[0] - lower_box[2], CANVAS[1] - lower_box[3]]
        report['head_crop_check'] = {**check, 'upper_head_inside': check['head_inside'],
                                     'lower_head_box': lower_box, 'lower_clearance_pixels': clearance,
                                     'lower_head_inside': all(c >= m - 1e-8 for c, m in zip(clearance, check.get('margins_pixels', [check['margin_pixels']] * 4))),
                                     'annotation_source': 'Agent visual annotation; not semantic head detection'}
        if not (report['head_crop_check']['upper_head_inside'] and report['head_crop_check']['lower_head_inside']):
            raise RenderError('HEAD_CROP_UNSUPPORTED', 'The annotated complete head would be clipped in one of the panels.')
    body = transform['upper_body_check']
    upper_box = body['box_panel']
    lower_box = to_lower(upper_box)
    rect = transform['photo_rect']
    report['upper_body_check'] = {**body, 'lower_box': lower_box,
                                  'upper_inside': all(upper_box[i] >= rect[i] - 1e-8 if i < 2 else upper_box[i] <= rect[i] + 1e-8 for i in range(4)),
                                  'lower_inside': lower_box[0] >= -1e-8 and lower_box[1] >= PANEL[1] - 1e-8 and lower_box[2] <= CANVAS[0] + 1e-8 and lower_box[3] <= CANVAS[1] + 1e-8,
                                  'semantic_waist_detection': False}
    if not (report['upper_body_check']['upper_inside'] and report['upper_body_check']['lower_inside']):
        raise RenderError('BODY_REGION_CLIPPED', 'The protected visible upper body would be clipped.')
    report['canonical'] = {'bbox': list(bbox), 'sha256': sha256(work / 'canonical-subject.png'), 'alpha_sha256': hashlib.sha256(canonical.getchannel('A').tobytes()).hexdigest(), 'created_once': True}
    report['anchor'] = {**anchor_record, 'upper': list(anchor), 'lower': list(end), 'source_normalized': [(anchor[i] + transform['crop_offset'][i]) / transform['raster_scale'][i] / source.size[i] for i in (0, 1)]}
    theme, color_source = palette['theme'], palette['metadata']['theme_source']
    color = paper.parse_color(theme)
    paper.load_python_image_backend()
    with Image.open(PAPER) as stock:
        texture = paper.recolor(paper.cover_crop(stock, *PANEL), color)
    texture.save(work / 'paper.png')
    photo = mount_photo(photo, rect, texture, report)
    photo.save(work / 'upper-photo.png')
    canvas = Image.new('RGBA', CANVAS)
    canvas.alpha_composite(photo, (0, 0))
    canvas.paste(texture, (0, PANEL[1]))
    glow = Image.new('RGBA', PANEL, palette['glow'])
    glow.putalpha(alpha.filter(ImageFilter.GaussianBlur(10)).point(lambda p: round(p * .4)))
    canvas.alpha_composite(glow, (0, 0))
    cream = Image.new('RGBA', canonical.size, palette['silhouette'])
    cream.putalpha(canonical.getchannel('A'))
    cream.save(work / 'upper-subject.png')
    lower_layer.save(work / 'lower-subject.png')
    # Validate against the source cutout, allowing only the recorded fit and edge fade.
    expected = canonical
    if lower_layer.size != canonical.size:
        expected = canonical.resize(lower_layer.size, Image.Resampling.LANCZOS)
    faded = report['adaptive'].get('floating_cut_edges_feathered')
    if faded and any(faded):
        expected, _ = _feather_floating_cuts(expected, faded, lower)
    with Image.open(work / 'lower-subject.png') as saved_lower:
        lower_rgb_verified = saved_lower.convert('RGB').tobytes() == expected.convert('RGB').tobytes()
        lower_rgba_verified = saved_lower.convert('RGBA').tobytes() == expected.tobytes()
    alpha_verified = cream.getchannel('A').tobytes() == canonical.getchannel('A').tobytes()
    if not (alpha_verified and lower_rgb_verified and lower_rgba_verified):
        raise RenderError('SUBJECT_CHECK_FAILED', 'Subject verification failed before compositing.')
    canvas.alpha_composite(cream, (bbox[0], bbox[1]))
    canvas.alpha_composite(lower_layer, lower)
    for im, pos, _ in english + japanese:
        canvas.alpha_composite(im, pos)
    protected.save(work / 'connector-protected.png')
    stroke_alpha = connector.render_mask(candidate['points'], CANVAS, 6.24, 6, candidate['texture_seed'], .58)
    collisions = connector.validate_rendered_mask(stroke_alpha, protected, anchor, end, candidate['contact_radius'])
    if collisions:
        raise RenderError('CONNECTOR_COLLISION', f'The complete rendered stroke overlaps {collisions} protected pixels.', 'Use another clear contour anchor or shorter copy.')
    stroke = Image.new('RGBA', CANVAS, palette['accent'])
    stroke.putalpha(stroke_alpha)
    stroke.save(work / 'connector.png')
    canvas.alpha_composite(stroke)
    if canvas.size != CANVAS or canvas.getchannel('A').getextrema() != (255, 255):
        raise RenderError('CANVAS_CHECK_FAILED', 'Expected a completely opaque 1200x1600 collage.')
    canvas.resize((400, 533), Image.Resampling.LANCZOS).convert('RGB').save(work / 'preview.jpg', quality=94)
    canvas.convert('RGB').save(final, format='PNG')
    report.update({
        'status': 'success', 'canvas': list(CANVAS), 'split_y': PANEL[1],
        'theme': theme, 'theme_source': color_source, 'accent': palette['accent'],
        'upper_position': [bbox[0], bbox[1]], 'lower_position': list(lower),
        'lower_scale_ratio': round(lower_ratio, 4), 'alpha_reused_exactly': alpha_verified,
        'lower_rgb_matches_canonical': lower_rgb_verified,
        'lower_layer_rgba_matches_canonical': lower_rgba_verified,
        'text': [record for _, _, record in english + japanese],
        'connector': {
            'template': candidate['template']['id'], 'mirrored': candidate['mirrored'],
            'reversed': candidate.get('reversed', False), 'spread': candidate['spread'],
            'stroke_width': 6.24, 'contact_radius': candidate['contact_radius'],
            'texture_seed': candidate['texture_seed'], 'collision_pixels': collisions,
            'protection': report['adaptive'].get('connector_protection', 'avoid-silhouette'),
        },
        'output': str(final), 'output_sha256': sha256(final),
        'visual_review_required': [
            'Chosen subject and props included by segmentation',
            'Identity, anatomy and expression of source retained',
            'Connector endpoints on the intended subject contours',
            'English meaning and Japanese fluency',
            'Upper framing, paper margins and overall balance',
        ],
    })
    return final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    config_input = parser.add_mutually_exclusive_group(required=True)
    config_input.add_argument('--config', help='JSON brief path, or - to read JSON from stdin')
    config_input.add_argument('--config-json', help='JSON brief as one argument; relative image paths use the current directory')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    report = {'status': 'failed', 'renderer': 'redthread-classic-simple', 'image_generation_used': False, 'runtime': {'python': platform.python_version(), 'pillow': PILLOW_VERSION}, 'visual_review': 'not_performed'}
    final = out / 'outputs' / 'final.png'
    if final.exists():
        print(json.dumps({'status': 'failed', 'image_generation_used': False,
                          'error': {'code': 'OUTPUT_EXISTS', 'message': 'Use a new output directory.'}}))
        return 2
    (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        config = read_config_json(args.config_json) if args.config_json is not None else read_config(args.config)
        report['seed'] = config['seed']
        brief_path = out / 'work' / 'brief.json'
        brief_path.parent.mkdir(parents=True, exist_ok=True)
        brief_path.write_text(json.dumps(config, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        report['brief'] = str(brief_path)
        final = render(config, out, report)
    except (RenderError, OSError, ValueError) as exc:
        (out / 'outputs' / 'final.png').unlink(missing_ok=True)
        report['status'] = 'failed'
        report['error'] = {'code': getattr(exc, 'code', 'RENDER_FAILED'), 'message': getattr(exc, 'message', str(exc)), 'remedy': getattr(exc, 'remedy', 'Check the supplied images and brief.'), 'details': getattr(exc, 'details', {})}
        (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(str(exc), file=sys.stderr)
        print(f'Report: {out / "report.json"}', file=sys.stderr)
        print(json.dumps({'status': report['status'], 'report': str(out / 'report.json'),
                          'brief': report.get('brief'), 'image_generation_used': False,
                          'error': report['error'], 'visual_review': 'not_performed'}, ensure_ascii=False))
        return 2
    (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({
        'status': 'success', 'output': str(final), 'report': str(out / 'report.json'),
        'brief': report['brief'],
        'segmentation': report.get('segmentation'),
        'background': report.get('background'),
        'image_generation_used': report['image_generation_used'],
        'composition': {
            'layout_mode': report.get('transform', {}).get('layout_mode'),
            'japanese_layout_mode': report.get('japanese_layout_mode'),
            'fallback_reason': report.get('fallback_reason'),
            'crop_offset': report.get('transform', {}).get('crop_offset'),
            'lower_position': report.get('lower_position'),
            'framing_attempts': len(report.get('framing_attempts', [])),
            'routing_attempts': report.get('routing_attempt_count', 0),
            'routing_attempt_limit': report.get('routing_attempt_limit', 96),
            'adaptive': {key: value for key, value in report.get('adaptive', {}).items() if key != 'frames_tried'},
        },
        'checks': {
            'glyph_coverage': report['glyph_coverage'],
            'source_pixels_unchanged': report['background']['source_pixels_unchanged'],
            'alpha_reused_exactly': report['alpha_reused_exactly'],
            'lower_layer_rgba_matches_canonical': report['lower_layer_rgba_matches_canonical'],
            'lower_scale_ratio': report['lower_scale_ratio'],
            'connector_collision_pixels': report['connector']['collision_pixels'],
            'connector_protection': report['connector']['protection'],
            'head_crop_check': report.get('head_crop_check'),
            'upper_body_check': report.get('upper_body_check'),
        },
        'artifact': {
            'type': 'image', 'path': str(final), 'mime_type': 'image/png',
            'relative_path': artifact_relative_path(final),
            'width': report['canvas'][0], 'height': report['canvas'][1],
            'sha256': report['output_sha256'],
        },
        'visual_review': 'not_performed',
        'visual_review_required': report['visual_review_required'],
    }, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
