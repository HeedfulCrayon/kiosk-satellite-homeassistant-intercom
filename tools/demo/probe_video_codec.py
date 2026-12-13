"""Local camera-free H.264 test: FFmpeg→Chromium and Chromium→FFmpeg."""
import re
import subprocess

from playwright.sync_api import sync_playwright


def ffmpeg(*args, data=None):
    return subprocess.run(['ffmpeg', '-v', 'error', *args], input=data,
                          stdout=subprocess.PIPE, check=True, timeout=15).stdout


def h264_codec(stream):
    sps = re.search(rb'\0\0\x01\x67(.{3})', stream, re.DOTALL)
    if not sps:
        raise AssertionError('missing SPS in Annex B keyframe')
    if not re.search(rb'\0\0\x01\x68', stream):
        raise AssertionError('missing PPS in Annex B keyframe')
    return 'avc1.' + sps.group(1).hex()


def main():
    incoming = ffmpeg('-f', 'lavfi', '-i', 'color=red:size=160x96:rate=15',
                      '-frames:v', '1', '-c:v', 'libx264', '-profile:v', 'baseline',
                      '-tune', 'zerolatency', '-f', 'h264', 'pipe:1')

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=p.chromium.executable_path)
        page = browser.new_page()
        page.route('http://localhost/', lambda route: route.fulfill(
            content_type='text/html', body='<!doctype html><title>Issue 24 codec probe</title>'))
        page.goto('http://localhost/')
        result = page.evaluate('''async ({stream, codec}) => {
          if (!isSecureContext) throw new Error('expected a secure browser context');
          const canvas = document.createElement('canvas');
          canvas.width = 160;
          canvas.height = 96;
          const ctx = canvas.getContext('2d');
          const decoded = [];
          const errors = [];
          const decoder = new VideoDecoder({
            output(frame) {
              ctx.drawImage(frame, 0, 0);
              decoded.push([...ctx.getImageData(80, 48, 1, 1).data]);
              frame.close();
            },
            error: error => errors.push(String(error)),
          });
          const decodeConfig = {codec, codedWidth: 160, codedHeight: 96, optimizeForLatency: true};
          if (!(await VideoDecoder.isConfigSupported(decodeConfig)).supported) {
            throw new Error('H.264 decode configuration unsupported');
          }
          decoder.configure(decodeConfig);
          decoder.decode(new EncodedVideoChunk({type: 'key', timestamp: 0, data: Uint8Array.from(stream)}));
          await decoder.flush();
          decoder.close();

          ctx.fillStyle = '#00ff00';
          ctx.fillRect(0, 0, 160, 96);
          const encoded = [];
          const encoder = new VideoEncoder({
            output(chunk) {
              const bytes = new Uint8Array(chunk.byteLength);
              chunk.copyTo(bytes);
              encoded.push({type: chunk.type, bytes: [...bytes]});
            },
            error: error => errors.push(String(error)),
          });
          const encodeConfig = {codec: 'avc1.42001f', width: 160, height: 96,
            bitrate: 250000, framerate: 15, latencyMode: 'realtime', avc: {format: 'annexb'}};
          if (!(await VideoEncoder.isConfigSupported(encodeConfig)).supported) {
            throw new Error('H.264 encode configuration unsupported');
          }
          encoder.configure(encodeConfig);
          const frame = new VideoFrame(canvas, {timestamp: 0});
          encoder.encode(frame, {keyFrame: true});
          frame.close();
          await encoder.flush();
          encoder.close();
          if (errors.length) throw new Error(errors.join('; '));
          return {decoded, encoded};
        }''', {'stream': list(incoming), 'codec': h264_codec(incoming)})
        browser_version = browser.version
        browser.close()

    assert len(result['decoded']) == 1, result['decoded']
    red, green, blue, _ = result['decoded'][0]
    assert red >= 230 and green < 25 and blue < 25, result['decoded']
    assert len(result['encoded']) == 1 and result['encoded'][0]['type'] == 'key'
    outgoing = bytes(result['encoded'][0]['bytes'])
    raw = ffmpeg('-f', 'h264', '-i', 'pipe:0', '-frames:v', '1', '-pix_fmt', 'rgb24',
                 '-f', 'rawvideo', 'pipe:1', data=outgoing)
    assert len(raw) == 160 * 96 * 3, len(raw)
    offset = (48 * 160 + 80) * 3
    red, green, blue = raw[offset:offset + 3]
    assert green >= 230 and red < 25 and blue < 25, (red, green, blue)
    print(f'PASS: FFmpeg {h264_codec(incoming)} Annex B decoded by Chromium {browser_version}')
    print(f'PASS: Chromium {h264_codec(outgoing)} Annex B decoded by FFmpeg')
    print('Synthetic frames only; no camera, Companion app, or kiosk tested.')


if __name__ == "__main__":
    main()
