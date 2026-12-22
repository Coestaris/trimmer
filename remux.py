import json
import os
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from utils import run_with_separate_output


@dataclass
class RemuxInput:
    path: str
    streams: List[dict]
    duration: float
    chapter_count: int


def probe_remux_input(ffprobe: str, path: str) -> RemuxInput:
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise ValueError(f'Expected a file: {path}')

    code, stdout, stderr = run_with_separate_output([
        ffprobe, '-v', 'error', '-show_streams', '-show_format', '-show_chapters', '-of', 'json', path,
    ])
    if code != 0:
        details = stderr.strip() or stdout.strip() or f'FFprobe exited with code {code}.'
        raise ValueError(f'Unable to read {path}: {details}')

    data = json.loads(stdout)
    file_format = data.get('format', {})
    streams = data.get('streams', [])
    if not streams:
        raise ValueError(f'No streams found in {path}')

    try:
        duration = float(file_format.get('duration', 0))
    except (TypeError, ValueError):
        duration = 0

    return RemuxInput(path, streams, duration, len(data.get('chapters', [])))


def build_remux_args(inputs: List[RemuxInput], selected: Dict[str, List[int]],
                     chapter_source: Optional[str], output: str,
                     muxer: Optional[str] = None) -> Tuple[List[str], float]:
    """Map selected streams by their absolute input stream indexes."""
    sources = [source for source in inputs
               if selected.get(source.path) or source.path == chapter_source]
    input_indexes = {source.path: index for index, source in enumerate(sources)}
    args = ['-hide_banner', '-nostdin', '-loglevel', 'error', '-nostats',
            '-progress', 'pipe:1', '-y']
    for source in sources:
        args.extend(['-i', source.path])

    mapped_streams = []
    for source in sources:
        for stream in source.streams:
            if stream['index'] in selected.get(source.path, []):
                mapped_streams.append((source, stream))

    if not any(stream.get('codec_type') != 'attachment' for _, stream in mapped_streams):
        raise ValueError('Select at least one video, audio, subtitle or other media track.')

    for output_index, (source, stream) in enumerate(mapped_streams):
        args.extend(['-map', f'{input_indexes[source.path]}:{stream["index"]}'])
        # Explicit dispositions preserve default/forced flags even when tracks are removed.
        dispositions = [name for name, enabled in stream.get('disposition', {}).items() if enabled]
        args.extend([f'-disposition:{output_index}', '+'.join(dispositions) or '0'])

    # FFmpeg copies per-stream tags with each mapped stream (including attachment filenames/MIME types).
    # Use the first selected input for global tags and let the user choose a chapter source.
    metadata_source = input_indexes[mapped_streams[0][0].path]
    chapter_index = input_indexes.get(chapter_source, -1)
    args.extend(['-map_metadata', str(metadata_source), '-map_chapters', str(chapter_index), '-c', 'copy'])
    if muxer:
        args.extend(['-f', muxer])
    args.append(output)

    duration = max((source.duration for source in sources if selected.get(source.path)), default=0)
    return args, duration
