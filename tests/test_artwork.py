"""Unit tests for helpers/artwork.py."""

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, AsyncMock, patch
import pytest

from helpers.artwork import (
    crop_to_square_jpeg_async,
    embed_metadata_and_artwork_to_mp3,
    fetch_deezer_artwork_async,
    fetch_itunes_artwork_async,
    resolve_album_art,
)


@pytest.mark.asyncio
async def test_fetch_itunes_artwork_success(tmp_path):
    """Test fetching and parsing official artwork from iTunes Search API."""
    out_file = tmp_path / "itunes_cover.jpg"
    mock_payload = {
        "results": [
            {
                "collectionName": "Painting Pictures",
                "artistName": "Kodak Black",
                "trackName": "Tunnel Vision",
                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/100x100bb.jpg",
            }
        ]
    }

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = mock_payload

    # The async with mock
    mock_client = AsyncMock()
    mock_client.get.return_value = mock_resp
    mock_client_ctx = AsyncMock()
    mock_client_ctx.__aenter__.return_value = mock_client

    with patch("httpx.AsyncClient", return_value=mock_client_ctx), \
         patch("helpers.artwork.crop_to_square_jpeg_async", new_callable=AsyncMock, return_value=str(out_file)):
        res = await fetch_itunes_artwork_async("Kodak Black Tunnel Vision", out_file)

        assert res is not None
        assert res["artwork_path"] == str(out_file)
        assert res["album"] == "Painting Pictures"
        assert res["artist"] == "Kodak Black"
        assert res["title"] == "Tunnel Vision"


@pytest.mark.asyncio
async def test_fetch_itunes_artwork_empty_results(tmp_path):
    """Test iTunes search returns None when no songs match."""
    out_file = tmp_path / "itunes_empty.jpg"
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"results": []}

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_resp
    mock_client_ctx = AsyncMock()
    mock_client_ctx.__aenter__.return_value = mock_client

    with patch("httpx.AsyncClient", return_value=mock_client_ctx):
        res = await fetch_itunes_artwork_async("NonExistentTrackXYZ", out_file)
        assert res is None


@pytest.mark.asyncio
async def test_fetch_deezer_artwork_success(tmp_path):
    """Test fetching cover art from Deezer API."""
    out_file = tmp_path / "deezer_cover.jpg"
    mock_payload = {
        "data": [
            {
                "title": "Tunnel Vision",
                "artist": {"name": "Kodak Black"},
                "album": {
                    "title": "Painting Pictures",
                    "cover_big": "https://e-cdns-images.dzcdn.net/images/cover/500x500.jpg",
                },
            }
        ]
    }

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = mock_payload

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_resp
    mock_client_ctx = AsyncMock()
    mock_client_ctx.__aenter__.return_value = mock_client

    with patch("httpx.AsyncClient", return_value=mock_client_ctx), \
         patch("helpers.artwork.crop_to_square_jpeg_async", new_callable=AsyncMock, return_value=str(out_file)):
        res = await fetch_deezer_artwork_async("Kodak Black Tunnel Vision", out_file)

        assert res is not None
        assert res["artwork_path"] == str(out_file)
        assert res["album"] == "Painting Pictures"
        assert res["artist"] == "Kodak Black"


def test_resolve_album_art_itunes_primary(tmp_path):
    """Test resolve_album_art uses iTunes as first choice."""
    out_file = tmp_path / "final_cover.jpg"
    with patch("helpers.artwork.fetch_itunes_artwork_async", new_callable=AsyncMock, return_value={"artwork_path": str(out_file)}):
        result = resolve_album_art(
            artist="Kodak Black",
            song_name="Tunnel Vision",
            youtube_thumb_url="https://youtube.com/thumb.jpg",
            mp3_path=None,
            output_thumb_path=out_file,
        )
        assert result == str(out_file)


def test_resolve_album_art_fallback_to_youtube_crop(tmp_path):
    """Test resolve_album_art falls back to YouTube thumbnail square crop when APIs fail."""
    out_file = tmp_path / "fallback_cover.jpg"

    with patch("helpers.artwork.fetch_itunes_artwork_async", new_callable=AsyncMock, return_value=None), \
         patch("helpers.artwork.fetch_deezer_artwork_async", new_callable=AsyncMock, return_value=None), \
         patch("helpers.artwork.crop_to_square_jpeg_async", new_callable=AsyncMock, return_value=str(out_file)):
        result = resolve_album_art(
            artist="Unknown Artist",
            song_name="Obscure Track",
            youtube_thumb_url="https://i.ytimg.com/vi/xyz/hqdefault.jpg",
            mp3_path=None,
            output_thumb_path=out_file,
        )
        assert result == str(out_file)


def test_embed_metadata_and_artwork_to_mp3_success(tmp_path):
    """Test embedding metadata and cover art calls ffmpeg and updates target file."""
    fake_mp3 = tmp_path / "test.mp3"
    fake_mp3.write_bytes(b"dummy mp3 data")
    fake_art = tmp_path / "art.jpg"
    fake_art.write_bytes(b"dummy art data")

    def mock_ffmpeg(cmd, **kwargs):
        # Simulate temp output file creation
        out_file = Path(cmd[-1])
        out_file.write_bytes(b"tagged mp3 data")
        res = MagicMock()
        res.returncode = 0
        return res

    with patch("subprocess.run", side_effect=mock_ffmpeg):
        success = embed_metadata_and_artwork_to_mp3(
            mp3_path=fake_mp3,
            art_path=fake_art,
            title="Tunnel Vision",
            artist="Kodak Black",
        )
        assert success is True
        assert fake_mp3.read_bytes() == b"tagged mp3 data"


def test_embed_metadata_and_artwork_to_mp3_missing_files(tmp_path):
    """Test embed returns False if files do not exist."""
    fake_mp3 = tmp_path / "nonexistent.mp3"
    fake_art = tmp_path / "art.jpg"
    assert embed_metadata_and_artwork_to_mp3(fake_mp3, fake_art, "Title", "Artist") is False


def test_resolve_album_art_concurrent_deezer_fallback(tmp_path):
    """Test concurrent resolution falls back to Deezer when iTunes is empty/unavailable."""
    out_file = tmp_path / "deezer_fallback.jpg"
    with patch("helpers.artwork.fetch_itunes_artwork_async", new_callable=AsyncMock, return_value=None), \
         patch("helpers.artwork.fetch_deezer_artwork_async", new_callable=AsyncMock, return_value={"artwork_path": str(out_file)}):
        result = resolve_album_art(
            artist="Kodak Black",
            song_name="Tunnel Vision",
            youtube_thumb_url=None,
            mp3_path=None,
            output_thumb_path=out_file,
        )
        assert result == str(out_file)


@pytest.mark.asyncio
async def test_crop_to_square_jpeg_from_url(tmp_path):
    """Test crop_to_square_jpeg fetches URL bytes and invokes ffmpeg pipe."""
    out_file = tmp_path / "cropped_url.jpg"
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = b"FAKE_IMAGE_BYTES"

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_resp
    mock_client_ctx = AsyncMock()
    mock_client_ctx.__aenter__.return_value = mock_client

    mock_proc = AsyncMock()
    
    async def mock_communicate(input=None):
        out_file.write_bytes(b"CROPPED_JPEG")
    
    mock_proc.communicate = mock_communicate

    with patch("httpx.AsyncClient", return_value=mock_client_ctx), \
         patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        res = await crop_to_square_jpeg_async("https://example.com/cover.jpg", out_file)
        assert res == str(out_file)
        assert out_file.read_bytes() == b"CROPPED_JPEG"


def test_embed_metadata_and_artwork_in_place_with_mutagen(tmp_path):
    """Verify mutagen embeds ID3v2.3 title, artist, and front cover in-place without calling FFmpeg."""
    from mutagen.mp3 import MP3

    # Minimal valid MPEG-1 Layer III (128 kbps, 44.1 kHz, 417 bytes/frame) frames
    valid_frame = b"\xff\xfb\x90\x00" + (b"\x00" * 413)
    real_mp3 = tmp_path / "valid.mp3"
    real_mp3.write_bytes(valid_frame * 3)

    cover_jpg = tmp_path / "cover.jpg"
    cover_bytes = b"\xff\xd8\xff\xe0FAKE_JPEG_DATA\xff\xd9"
    cover_jpg.write_bytes(cover_bytes)

    with patch("subprocess.run") as mock_ffmpeg:
        success = embed_metadata_and_artwork_to_mp3(
            mp3_path=real_mp3,
            art_path=cover_jpg,
            title="Bohemian Rhapsody",
            artist="Queen",
        )

    assert success is True
    mock_ffmpeg.assert_not_called()

    tagged = MP3(str(real_mp3))
    assert str(tagged.tags["TIT2"]) == "Bohemian Rhapsody"
    assert str(tagged.tags["TPE1"]) == "Queen"
    apics = tagged.tags.getall("APIC")
    assert len(apics) == 1
    assert apics[0].type == 3
    assert apics[0].mime == "image/jpeg"
    assert apics[0].data == cover_bytes


@pytest.mark.asyncio
async def test_crop_to_square_jpeg_async_kills_hung_subprocess(tmp_path):
    """Verify crop_to_square_jpeg_async kills hung ffmpeg subprocess on timeout."""
    out_file = tmp_path / "hung.jpg"
    mock_proc = MagicMock()
    mock_proc.wait = AsyncMock(side_effect=asyncio.TimeoutError())
    mock_proc.kill = MagicMock()

    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        res = await crop_to_square_jpeg_async(str(tmp_path / "local.jpg"), out_file)

    assert res is None
    mock_proc.kill.assert_called_once()
