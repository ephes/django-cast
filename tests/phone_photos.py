"""Artificial photos with the layout of real phone files. All places are invented.

The order of the segments follows what Apple's own encoder (ImageIO) writes for a photo with an
HDR gain map: JFIF, EXIF, XMP, MPF, color profile, picture, and a second JPEG behind it.
"""

import struct
from io import BytesIO

from PIL import ExifTags, Image, ImageCms

from cast.image_metadata import GPS_INFO

PLACE = "Beispielstadt"
XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\0"
GAIN_MAP_XMP = (
    'xmlns:apdi="http://ns.apple.com/pixeldatainfo/1.0/" xmlns:HDRGainMap="http://ns.apple.com/HDRGainMap/1.0/" '
    'apdi:AuxiliaryImageType="urn:com:apple:photo:2020:aux:hdrgainmap" HDRGainMap:HDRGainMapVersion="65536"'
)
ULTRA_HDR_XMP = 'xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/" hdrgm:Version="1.0"'
CITY_XMP = f'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/" photoshop:City="{PLACE}"'
POSITION_XMP = 'xmlns:exif="http://ns.adobe.com/exif/1.0/" exif:GPSLatitude="12,30.0N" exif:GPSLongitude="34,15.0E"'


def xmp(attributes):
    return (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        f'<rdf:Description rdf:about="" {attributes}/></rdf:RDF></x:xmpmeta>'
    ).encode()


def exif(*, gps):
    result = Image.Exif()
    result[ExifTags.Base.Make] = "Example"
    result[ExifTags.Base.Orientation] = 6
    result[ExifTags.IFD.Exif] = {ExifTags.Base.DateTimeOriginal: "2026:12:01 10:00:00"}
    if gps:
        result[GPS_INFO] = {1: "N", 2: (12.0, 30.0, 0.0), 3: "E", 4: (34.0, 15.0, 0.0)}
    return result.tobytes()


def segment(marker, content):
    return struct.pack(">BBH", 0xFF, marker, len(content) + 2) + content


def jpeg(size, mode="RGB", segments=()):
    """A JPEG with these segments right behind its JFIF header."""
    output = BytesIO()
    Image.effect_mandelbrot(size, (-2, -1.5, 1, 1.5), 20).convert(mode).save(output, "JPEG", quality=92)
    data = output.getvalue()
    header = 2 + 18  # SOI and APP0
    return data[:header] + b"".join(segments) + data[header:]


def mpf(first, second):
    """The index of the pictures: big-endian, offsets from the byte order mark, like Apple writes it."""
    entries = struct.pack(">LLLHH", 0x030000, first, 0, 0, 0) + struct.pack(">LLLHH", 0, second, 0, 0, 0)
    ifd = struct.pack(">H", 3)
    ifd += struct.pack(">HHL4s", 0xB000, 7, 4, b"0100")
    ifd += struct.pack(">HHLL", 0xB001, 4, 1, 2)
    ifd += struct.pack(">HHLL", 0xB002, 7, len(entries), 8 + 2 + 3 * 12 + 4)
    return b"MPF\0" + b"MM\0*" + struct.pack(">L", 8) + ifd + struct.pack(">L", 0) + entries


def hdr_photo(*, gps=True, place_xmp="", second_gps=False, second_xmp="", ultra_hdr=False, cut_off=False, tail=b""):
    """A photo with a gain map, as iPhones (or with ``ultra_hdr`` Android phones) write it."""
    marker = ULTRA_HDR_XMP if ultra_hdr else GAIN_MAP_XMP
    second_segments = [segment(0xE1, XMP_HEADER + xmp(f"{marker} {second_xmp}"))]
    if second_gps:
        second_segments.insert(0, segment(0xE1, exif(gps=True)))
    second = jpeg((120, 80), "L", second_segments)

    def first(index):
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        return jpeg(
            (240, 160),
            segments=[
                segment(0xE1, exif(gps=gps)),
                segment(0xE1, XMP_HEADER + xmp(f"{ULTRA_HDR_XMP if ultra_hdr else ''} {place_xmp}")),
                segment(0xE2, index),
                segment(0xE2, b"ICC_PROFILE\0\x01\x01" + profile),
            ],
        )

    size = len(first(mpf(0, 0)))
    index = mpf(size, len(second))
    photo = first(index)
    # The offset of the second picture counts from the byte order mark in the index.
    offset = size - (photo.index(b"MPF\0") + 4)
    photo = photo.replace(index, index[:-8] + struct.pack(">L", offset) + index[-4:])
    assert len(photo) == size
    return photo + (b"" if cut_off else second) + tail
