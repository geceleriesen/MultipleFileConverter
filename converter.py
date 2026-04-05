import os, threading, uuid, subprocess, shutil, webbrowser, base64, io, json
from flask import Flask, render_template_string, request, jsonify, send_file
from PIL import Image, ImageDraw, ImageFilter, ImageEnhance, ImageOps

try:
    from moviepy import VideoFileClip, AudioFileClip, ImageClip
except ImportError:
    from moviepy.editor import VideoFileClip, AudioFileClip, ImageClip

from proglog import ProgressBarLogger
from pdf2docx import Converter as PdfToDocxConverter
import fitz

app = Flask(__name__)
WORKSPACE = "temp_workspace"
os.makedirs(WORKSPACE, exist_ok=True)
PROGRESS = {}
# Store active editing sessions: session_id -> {path, doc, type}
SESSIONS = {}

FORMATS = {
    "Görüntü": [".jpg",".jpeg",".png",".webp",".bmp",".gif",".tiff"],
    "Video":   [".mp4",".avi",".mkv",".mov",".webm",".flv"],
    "Ses":     [".mp3",".wav",".flac",".ogg",".m4a",".aac"],
    "Belge":   [".pdf",".docx"],
}

# ─── SESSION UPLOAD ───────────────────────────────────────────
@app.route('/session/upload', methods=['POST'])
def session_upload():
    """Upload a file and start an editing session. Returns session_id + preview."""
    f = request.files.get('file')
    if not f: return jsonify({'error':'no file'}),400
    sid = str(uuid.uuid4())
    ext = os.path.splitext(f.filename)[1].lower()
    path = os.path.join(WORKSPACE, f'{sid}_session{ext}')
    f.save(path)

    ftype = ''
    for cat, exts in FORMATS.items():
        if ext in exts: ftype = cat; break

    SESSIONS[sid] = {'path': path, 'ext': ext, 'ftype': ftype, 'filename': f.filename}

    result = {'session_id': sid, 'ftype': ftype, 'ext': ext, 'filename': f.filename}

    if ftype == 'Görüntü':
        result.update(_img_preview_data(path))
    elif ftype == 'Belge' and ext == '.pdf':
        result.update(_pdf_preview_data(path, 0))
        result['page_count'] = fitz.open(path).page_count
    elif ftype == 'Video':
        result.update(_video_thumb(path))
        result['duration'] = _media_duration(path)
    elif ftype == 'Ses':
        result['duration'] = _media_duration(path)
        result['waveform'] = _waveform(path)

    return jsonify(result)

# ─── PDF PAGE RENDER ──────────────────────────────────────────
@app.route('/session/<sid>/pdf_page/<int:page_num>', methods=['GET'])
def pdf_page(sid, page_num):
    s = SESSIONS.get(sid)
    if not s or s['ftype'] != 'Belge': return jsonify({'error':'not found'}),404
    data = _pdf_preview_data(s['path'], page_num)
    doc = fitz.open(s['path'])
    data['page_count'] = doc.page_count
    doc.close()
    return jsonify(data)

# ─── PDF APPLY OVERLAYS ───────────────────────────────────────
@app.route('/session/<sid>/pdf_apply', methods=['POST'])
def pdf_apply(sid):
    """Apply overlays from ALL pages and return edited PDF."""
    s = SESSIONS.get(sid)
    if not s: return jsonify({'error':'session not found'}),404

    data = request.json
    # pages_data: dict of { "0": {overlays, canvas_w, canvas_h}, "1": {...}, ... }
    pages_data = data.get('pages_data', {})
    # legacy single-page support
    if not pages_data and data.get('overlays') is not None:
        pages_data = {str(data.get('page',0)): {
            'overlays': data.get('overlays', []),
            'canvas_w': data.get('canvas_w', 893),
            'canvas_h': data.get('canvas_h', 1263),
        }}

    task_id  = str(uuid.uuid4())
    out_path = os.path.join(WORKSPACE, f'{task_id}_pdf_out.pdf')
    in_path  = s['path']

    try:
        doc = fitz.open(in_path)

        for page_str, pdata in pages_data.items():
            page_num  = int(page_str)
            if page_num >= doc.page_count: continue
            overlays  = pdata.get('overlays', [])
            canvas_w  = pdata.get('canvas_w', 893)
            canvas_h  = pdata.get('canvas_h', 1263)

            page     = doc[page_num]
            pw, ph   = page.rect.width, page.rect.height
            sx       = pw / canvas_w
            sy       = ph / canvas_h

            for ov in overlays:
                ox = ov.get('x', 0) * sx
                oy = ov.get('y', 0) * sy
                ow = ov.get('w', 100) * sx
                oh = ov.get('h', 40) * sy

                if ov['type'] == 'text':
                    color_hex = ov.get('color','#8b5cf6').lstrip('#')
                    cr = int(color_hex[0:2],16)/255
                    cg = int(color_hex[2:4],16)/255
                    cb = int(color_hex[4:6],16)/255
                    fs = max(6, int(ov.get('fontSize', 18) * sy))
                    page.insert_text(
                        fitz.Point(ox, oy + fs),
                        ov.get('text',''),
                        fontsize=fs, color=(cr,cg,cb),
                        fill_opacity=float(ov.get('opacity',1.0))
                    )
                elif ov['type'] == 'image':
                    img_b64 = ov.get('src','')
                    if ',' in img_b64: img_b64 = img_b64.split(',')[1]
                    img_bytes = base64.b64decode(img_b64)
                    rect = fitz.Rect(ox, oy, ox+ow, oy+oh)
                    page.insert_image(rect, stream=img_bytes)

        doc.save(out_path)
        doc.close()

        base_name = os.path.splitext(s['filename'])[0]
        return send_file(out_path, as_attachment=True,
                         download_name=f'{base_name}_edited.pdf')
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ─── IMAGE APPLY ──────────────────────────────────────────────
@app.route('/session/<sid>/img_apply', methods=['POST'])
def img_apply(sid):
    """Apply all canvas edits to the image and return for download."""
    s = SESSIONS.get(sid)
    if not s: return jsonify({'error':'session not found'}),404

    data = request.json or {}
    task_id = str(uuid.uuid4())
    ext = s['ext']
    out_path = os.path.join(WORKSPACE, f'{task_id}_img_out{ext}')

    try:
        img = Image.open(s['path'])
        orig_w, orig_h = img.size
        canvas_w = data.get('canvas_w') or orig_w
        canvas_h = data.get('canvas_h') or orig_h
        canvas_w = max(1, float(canvas_w))
        canvas_h = max(1, float(canvas_h))
        sx = orig_w / canvas_w
        sy = orig_h / canvas_h

        # crop
        crop = data.get('crop')
        if crop:
            cx = int(crop['x']*sx); cy = int(crop['y']*sy)
            cw = int(crop['w']*sx); ch = int(crop['h']*sy)
            if cw>0 and ch>0:
                img = img.crop((cx,cy,cx+cw,cy+ch))
                orig_w,orig_h = img.size
                sx = orig_w/cw; sy = orig_h/ch

        # resize
        resize = data.get('resize')
        if resize:
            img = img.resize((int(resize['w']), int(resize['h'])), Image.LANCZOS)

        # rotate
        if data.get('rotate'):
            img = img.rotate(-int(data['rotate']), expand=True)
        if data.get('flip') == 'h': img = ImageOps.mirror(img)
        elif data.get('flip') == 'v': img = ImageOps.flip(img)

        # filters
        adj = data.get('adjust',{})
        if adj.get('brightness',1) != 1: img = ImageEnhance.Brightness(img).enhance(adj['brightness'])
        if adj.get('contrast',1)   != 1: img = ImageEnhance.Contrast(img).enhance(adj['contrast'])
        if adj.get('saturation',1) != 1: img = ImageEnhance.Color(img).enhance(adj['saturation'])
        if adj.get('sharpness',1)  != 1: img = ImageEnhance.Sharpness(img).enhance(adj['sharpness'])
        fx = data.get('filter','none')
        if fx == 'blur':      img = img.filter(ImageFilter.GaussianBlur(2))
        elif fx == 'sharpen': img = img.filter(ImageFilter.SHARPEN)
        elif fx == 'grayscale': img = ImageOps.grayscale(img).convert('RGB')
        elif fx == 'sepia':
            img = ImageOps.grayscale(img).convert('RGB')
            r2,g2,b2 = img.split()
            r2 = r2.point(lambda i: min(255,int(i*1.1)))
            b2 = b2.point(lambda i: int(i*0.6))
            img = Image.merge('RGB',(r2,g2,b2))
        elif fx == 'invert': img = ImageOps.invert(img.convert('RGB'))
        elif fx == 'emboss': img = img.filter(ImageFilter.EMBOSS)

        # overlays (text/image stamps on top)
        overlays = data.get('overlays',[])
        if overlays:
            if img.mode != 'RGBA': img = img.convert('RGBA')
            overlay_layer = Image.new('RGBA', img.size, (0,0,0,0))
            draw = ImageDraw.Draw(overlay_layer)
            iw, ih = img.size
            oscx = iw / canvas_w
            oscy = ih / canvas_h
            for ov in overlays:
                ox = int(ov.get('x',0)*oscx); oy = int(ov.get('y',0)*oscy)
                if ov['type'] == 'text':
                    color_hex = ov.get('color','#ffffff').lstrip('#')
                    cr = int(color_hex[0:2],16); cg = int(color_hex[2:4],16); cb = int(color_hex[4:6],16)
                    opacity = int(float(ov.get('opacity',1.0))*255)
                    txt = ov.get('text','')
                    if txt:
                        try:
                            from PIL import ImageFont
                            font_size = max(12, int(ov.get('fontSize',24) * oscy))
                            try:
                                font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf', font_size)
                            except:
                                font = ImageFont.load_default()
                            draw.text((ox,oy), txt, fill=(cr,cg,cb,opacity), font=font)
                        except Exception:
                            draw.text((ox,oy), txt, fill=(cr,cg,cb,opacity))
                elif ov['type'] == 'image':
                    img_b64 = ov.get('src','')
                    if ',' in img_b64: img_b64 = img_b64.split(',')[1]
                    stamp = Image.open(io.BytesIO(base64.b64decode(img_b64))).convert('RGBA')
                    ow2 = int(ov.get('w',100)*oscx); oh2 = int(ov.get('h',100)*oscy)
                    stamp = stamp.resize((max(1,ow2),max(1,oh2)), Image.LANCZOS)
                    overlay_layer.paste(stamp,(ox,oy),stamp)
            img = Image.alpha_composite(img, overlay_layer)

        if ext in ('.jpg','.jpeg') and img.mode in ('RGBA','P','LA'):
            img = img.convert('RGB')
        img.save(out_path)
        base_name = os.path.splitext(s['filename'])[0]
        return send_file(out_path, as_attachment=True, download_name=f'{base_name}_edited{ext}')
    except Exception as e:
        return jsonify({'error':str(e)}),500

# ─── HELPERS ─────────────────────────────────────────────────
def _img_preview_data(path):
    img = Image.open(path)
    ow, oh = img.size
    img.thumbnail((960, 700), Image.LANCZOS)
    buf = io.BytesIO()
    fmt = 'PNG' if img.mode == 'RGBA' else 'JPEG'
    img.save(buf, format=fmt, quality=88)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return {
        'preview': f'data:image/{fmt.lower()};base64,{b64}',
        'preview_w': img.width, 'preview_h': img.height,
        'orig_w': ow, 'orig_h': oh
    }

def _pdf_preview_data(path, page_num=0):
    doc = fitz.open(path)
    if page_num >= doc.page_count: page_num = 0
    page = doc[page_num]
    mat = fitz.Matrix(1.6, 1.6)
    pix = page.get_pixmap(matrix=mat)
    png = pix.tobytes('png')
    b64 = base64.b64encode(png).decode()
    pw, ph = page.rect.width, page.rect.height
    doc.close()
    return {
        'preview': f'data:image/png;base64,{b64}',
        'preview_w': pix.width, 'preview_h': pix.height,
        'pdf_w': pw, 'pdf_h': ph, 'page': page_num
    }

def _video_thumb(path):
    tid = str(uuid.uuid4())
    thumb = os.path.join(WORKSPACE, f'{tid}_thumb.jpg')
    subprocess.run(['ffmpeg','-y','-i',path,'-ss','0','-vframes','1',
                    '-vf','scale=720:-1',thumb], capture_output=True, timeout=30)
    if os.path.exists(thumb):
        with open(thumb,'rb') as f: data = f.read()
        b64 = base64.b64encode(data).decode()
        return {'preview': f'data:image/jpeg;base64,{b64}'}
    return {'preview': ''}

def _media_duration(path):
    r = subprocess.run(['ffprobe','-v','quiet','-show_entries','format=duration',
                        '-of','default=noprint_wrappers=1:nokey=1', path],
                       capture_output=True, text=True)
    try: return float(r.stdout.strip())
    except: return 0

def _waveform(path, points=200):
    """Extract waveform amplitude data using ffmpeg."""
    try:
        r = subprocess.run([
            'ffmpeg','-i',path,'-ac','1','-filter:a',
            f'aresample=8000,asetnsamples=n={points}:p=0',
            '-map','0:a','-c:a','pcm_s16le','-f','data','-'
        ], capture_output=True, timeout=30)
        if r.returncode == 0 and r.stdout:
            import struct
            raw = r.stdout
            n = len(raw)//2
            samples = struct.unpack(f'{n}h', raw[:n*2])
            mx = max(abs(s) for s in samples) or 1
            step = max(1, n//points)
            wave = [abs(samples[i*step])/mx for i in range(min(points, n//step))]
            return wave
    except: pass
    # fallback: generate fake waveform
    import math, random
    return [abs(math.sin(i*0.3))*0.7 + random.random()*0.3 for i in range(points)]

# ─── MAIN CONVERSION ─────────────────────────────────────────
@app.route('/upload_and_convert', methods=['POST'])
def upload_and_convert():
    if 'file' not in request.files: return jsonify({'error':'Dosya bulunamadı'}),400
    file = request.files['file']
    task_id = str(uuid.uuid4())
    input_ext  = os.path.splitext(file.filename)[1].lower()
    target_ext = request.form.get('target_format')
    in_path  = os.path.join(WORKSPACE, f'{task_id}_in{input_ext}')
    out_path = os.path.join(WORKSPACE, f'{task_id}_out{target_ext}')
    file.save(in_path)
    # Handle optional background video upload
    bg_video_path = ''
    bg_file = request.files.get('bg_video')
    if bg_file and bg_file.filename:
        bg_ext = os.path.splitext(bg_file.filename)[1].lower()
        bg_video_path = os.path.join(WORKSPACE, f'{task_id}_bgvid{bg_ext}')
        bg_file.save(bg_video_path)

    opts = {
        'file_type':      request.form.get('file_type'),
        'target_ext':     target_ext,
        'trim_start':     request.form.get('trim_start'),
        'trim_end':       request.form.get('trim_end'),
        'crop_mode':      request.form.get('crop_mode','none'),
        'video_res':      request.form.get('video_res','original'),
        'audio_visual':   request.form.get('audio_visual','bars_purple'),
        'audio_bitrate':  request.form.get('audio_bitrate',''),
        'audio_channels': request.form.get('audio_channels',''),
        'bg_video_path':  bg_video_path,
    }
    PROGRESS[task_id] = {'status':'starting','progress':0.0,'output_path':out_path,
                         'output_name':os.path.splitext(file.filename)[0]+target_ext}
    t = threading.Thread(target=process_conversion, args=(task_id,in_path,out_path,opts))
    t.daemon = True; t.start()
    return jsonify({'task_id':task_id})

@app.route('/progress/<task_id>')
def get_progress(task_id):
    return jsonify(PROGRESS.get(task_id,{'status':'not_found'}))

@app.route('/download/<task_id>')
def download_file(task_id):
    data = PROGRESS.get(task_id)
    if data and data['status']=='completed' and os.path.exists(data['output_path']):
        return send_file(data['output_path'],as_attachment=True,download_name=data['output_name'])
    return 'Dosya bulunamadı.',404

# ─── CONVERSION ENGINE ───────────────────────────────────────
class WebLogger(ProgressBarLogger):
    def __init__(self,tid): super().__init__(); self.tid=tid
    def bars_callback(self,bar,attr,value,old_value=None):
        total=self.bars[bar].get('total',1)
        if total>0 and self.tid in PROGRESS:
            PROGRESS[self.tid].update({'status':'converting','progress':value/total})

def safe_trim(clip,s,e):
    try:
        start=float(s) if s else 0; end=float(e) if e else clip.duration
        if 0<=start<clip.duration and start<end:
            fn='subclipped' if hasattr(clip,'subclipped') else 'subclip'
            return getattr(clip,fn)(start,min(end,clip.duration))
    except: pass
    return clip

def safe_crop(clip,mode):
    if mode=='none': return clip
    w,h=clip.size; ratios={'1:1':1.0,'9:16':9/16,'16:9':16/9,'4:3':4/3,'3:2':3/2,'21:9':21/9}
    tr=ratios.get(mode,1.0); cr=w/h
    if cr>tr: nw=int(h*tr);x1=(w-nw)//2;x2,y1,y2=x1+nw,0,h
    else: nh=int(w/tr);y1=(h-nh)//2;x1,x2,y2=0,w,y1+nh
    try:
        fn='cropped' if hasattr(clip,'cropped') else None
        if fn: return clip.cropped(x1=x1,y1=y1,x2=x2,y2=y2)
        from moviepy.video.fx.all import crop
        return crop(clip,x1=x1,y1=y1,x2=x2,y2=y2)
    except: return clip

def safe_resize(clip,res):
    if res=='original': return clip
    try:
        fn='resized' if hasattr(clip,'resized') else 'resize'
        return getattr(clip,fn)(height=int(res))
    except: return clip

def gen_animated_visualizer(audio_clip, style, duration, fps=24):
    import numpy as np, math
    try:
        from moviepy import VideoClip
    except ImportError:
        from moviepy.editor import VideoClip
    W, H = 1280, 720
    if style == 'bars_purple':
        def make_frame(t):
            frame = np.zeros((H,W,3),dtype=np.uint8)
            bg = np.linspace(0,1,H).reshape(-1,1)
            frame[:,:,2]=(20+bg*90).astype(np.uint8)
            frame[:,:,0]=(10+bg*15).astype(np.uint8)
            frame[:,:,1]=(12+bg*28).astype(np.uint8)
            n=32; bw=22; gap=5; total=n*(bw+gap); sx=(W-total)//2
            for i in range(n):
                ph=t*5.5+i*0.38; h=int(35+200*abs(math.sin(ph)))
                x0=sx+i*(bw+gap); x1=x0+bw; y0=H//2-h//2; y1=H//2+h//2
                if y0>=y1 or x0<0 or x1>W: continue
                br=int(160+90*abs(math.sin(ph*0.9)))
                frame[y0:y1,x0:x1,0]=min(255,br)
                frame[y0:y1,x0:x1,2]=min(255,int(210+45*abs(math.sin(ph*1.2))))
                frame[y0:y1,x0:x1,1]=min(255,int(50+40*abs(math.sin(ph*1.5))))
            return frame
    elif style == 'bars_cyan':
        def make_frame(t):
            frame = np.zeros((H,W,3),dtype=np.uint8)
            bg=np.linspace(0,1,H).reshape(-1,1)
            frame[:,:,2]=(15+bg*60).astype(np.uint8)
            frame[:,:,0]=(5+bg*10).astype(np.uint8)
            frame[:,:,1]=(18+bg*55).astype(np.uint8)
            n=40; bw=16; gap=4; total=n*(bw+gap); sx=(W-total)//2
            for i in range(n):
                ph=t*6+i*0.3; h=int(20+240*abs(math.sin(ph)))
                x0=sx+i*(bw+gap); x1=x0+bw; y0=H//2-h//2; y1=H//2+h//2
                if y0>=y1 or x0<0 or x1>W: continue
                frame[y0:y1,x0:x1,1]=min(255,int(160+90*abs(math.sin(ph*0.8))))
                frame[y0:y1,x0:x1,2]=min(255,int(180+70*abs(math.sin(ph*1.1))))
                frame[y0:y1,x0:x1,0]=min(255,int(10+20*abs(math.sin(ph))))
            return frame
    elif style == 'wave_green':
        def make_frame(t):
            frame = np.zeros((H,W,3),dtype=np.uint8)
            frame[:,:,1]=8; frame[:,:,0]=5; frame[:,:,2]=12
            pts_x=np.arange(W)
            for line in range(3):
                amp=80-line*20; freq=0.012+line*0.003
                pts_y=(H//2+amp*np.sin(2*math.pi*freq*pts_x+t*4+line)).astype(int)
                pts_y=np.clip(pts_y,2,H-3); thick=3-line
                for dx in range(W):
                    y=pts_y[dx]
                    gv=min(255,int(100+155*abs(math.sin(t*3+dx*0.02))))
                    frame[y-thick:y+thick,dx,1]=gv
                    frame[y-thick:y+thick,dx,0]=min(255,int(gv*0.3))
                    frame[y-thick:y+thick,dx,2]=min(255,int(gv*0.6))
            return frame
    elif style == 'circles':
        def make_frame(t):
            frame = np.zeros((H,W,3),dtype=np.uint8)
            cy2,cx2=H//2,W//2; Y,X=np.ogrid[:H,:W]
            dist=np.sqrt((X-cx2)**2+(Y-cy2)**2).astype(float)
            for r in range(8):
                ph=t*3+r*0.7; rr=60+r*70+30*math.sin(t*2+r)
                mask=(np.abs(dist-rr)<4)
                br=int(80+175*abs(math.sin(ph)))
                frame[mask,0]=min(255,br)
                frame[mask,2]=min(255,int(150+100*abs(math.sin(ph*1.3))))
                frame[mask,1]=min(255,int(30+60*abs(math.sin(ph*0.7))))
            return frame
    elif style == 'fire':
        def make_frame(t):
            frame = np.zeros((H,W,3),dtype=np.uint8)
            n=36; bw=20; gap=4; total=n*(bw+gap); sx=(W-total)//2
            for i in range(n):
                ph=t*4.5+i*0.5; h=int(50+220*abs(math.sin(ph)))
                x0=sx+i*(bw+gap); x1=x0+bw
                if x0<0 or x1>W: continue
                for y_off in range(h):
                    y=H//2+h//2-y_off
                    if y<0 or y>=H: continue
                    ratio=y_off/max(h,1)
                    frame[y,x0:x1,0]=min(255,int(220+35*ratio))
                    frame[y,x0:x1,1]=min(255,int(ratio*160))
                    frame[y,x0:x1,2]=min(255,int(ratio*ratio*40))
            return frame
    else:
        def make_frame(t):
            return np.zeros((H,W,3),dtype=np.uint8)
    clip = VideoClip(make_frame, duration=duration)
    return clip


def gen_looped_video_bg(video_path, audio_duration):
    try:
        from moviepy import VideoFileClip, concatenate_videoclips, vfx as mvfx
        has_vfx = True
    except ImportError:
        from moviepy.editor import VideoFileClip, concatenate_videoclips
        has_vfx = False; mvfx = None
    bg = VideoFileClip(video_path).without_audio()
    try:
        if bg.size[0] != 1280 or bg.size[1] != 720:
            bg = bg.resized((1280,720)) if hasattr(bg,'resized') else bg.resize((1280,720))
    except Exception:
        pass
    if bg.duration >= audio_duration:
        return bg.subclipped(0,audio_duration) if hasattr(bg,'subclipped') else bg.subclip(0,audio_duration)
    try:
        if has_vfx and hasattr(mvfx,'Loop'):
            return bg.with_effects([mvfx.Loop(duration=audio_duration)])
    except Exception:
        pass
    loops = int(audio_duration/bg.duration)+2
    looped = concatenate_videoclips([bg]*loops)
    return looped.subclipped(0,audio_duration) if hasattr(looped,'subclipped') else looped.subclip(0,audio_duration)

def process_conversion(task_id,in_path,out_path,opts):
    try:
        ft=opts['file_type']; tex=opts['target_ext']
        PROGRESS[task_id].update({'status':'converting','progress':0.05})
        if ft=='Görüntü':
            img=Image.open(in_path)
            if tex in ('.jpg','.jpeg','.bmp','.pdf') and img.mode in ('RGBA','P','LA'): img=img.convert('RGB')
            elif tex=='.png' and img.mode=='P': img=img.convert('RGBA')
            PROGRESS[task_id]['progress']=0.5
            if tex=='.pdf': img.save(out_path,'PDF',resolution=100.0)
            elif tex in ('.jpg','.jpeg'): img.save(out_path,'JPEG',quality=92)
            else: img.save(out_path)
        elif ft=='Video':
            log=WebLogger(task_id); clip=VideoFileClip(in_path)
            clip=safe_trim(clip,opts['trim_start'],opts['trim_end'])
            if tex in FORMATS['Ses']:
                kw={'logger':log}
                ab=opts.get('audio_bitrate')
                if ab: kw['bitrate']=ab
                clip.audio.write_audiofile(out_path,**kw)
            else:
                clip=safe_crop(clip,opts['crop_mode']); clip=safe_resize(clip,opts['video_res'])
                clip.write_videofile(out_path,logger=log)
            clip.close()
        elif ft=='Ses':
            log=WebLogger(task_id); clip=AudioFileClip(in_path)
            clip=safe_trim(clip,opts['trim_start'],opts['trim_end'])
            if tex in FORMATS['Video']:
                style=opts.get('audio_visual','bars_purple')
                bg_video_path=opts.get('bg_video_path','')
                PROGRESS[task_id]['progress']=0.08
                if bg_video_path and os.path.exists(bg_video_path):
                    # user-provided video, loop it
                    vc=gen_looped_video_bg(bg_video_path, clip.duration)
                elif style=='black':
                    # static black via ImageClip (fast)
                    img_black=Image.new('RGB',(1280,720),'#000000')
                    bp=os.path.join(WORKSPACE,f'bg_{task_id}.jpg')
                    img_black.save(bp)
                    vc=ImageClip(bp)
                    if hasattr(vc,'with_duration'): vc=vc.with_duration(clip.duration)
                    else: vc=vc.set_duration(clip.duration)
                else:
                    # animated visualizer
                    fps_out=24
                    vc=gen_animated_visualizer(clip, style, clip.duration, fps=fps_out)
                if hasattr(vc,'with_audio'): vc=vc.with_audio(clip)
                else: vc=vc.set_audio(clip)
                fps_write=1 if style=='black' else 24
                vc.write_videofile(out_path,fps=fps_write,logger=log,
                    codec='libx264',audio_codec='aac',
                    ffmpeg_params=['-crf','23','-preset','fast'])
                vc.close()
            else:
                kw={'logger':log}
                ab=opts.get('audio_bitrate'); ch=opts.get('audio_channels')
                if ab: kw['bitrate']=ab
                if ch: kw['ffmpeg_params']=['-ac',ch]
                clip.write_audiofile(out_path,**kw)
            clip.close()
        elif ft=='Belge':
            PROGRESS[task_id]['progress']=0.2; sx=os.path.splitext(in_path)[1].lower()
            if sx=='.pdf' and tex=='.docx':
                cv=PdfToDocxConverter(in_path); cv.convert(out_path,start=0,end=None); cv.close()
            elif sx=='.docx' and tex=='.pdf':
                PROGRESS[task_id]['progress']=0.4; out_dir=os.path.dirname(out_path)
                subprocess.run(['libreoffice','--headless','--convert-to','pdf',in_path,'--outdir',out_dir],
                               capture_output=True,text=True,timeout=120)
                base=os.path.splitext(os.path.basename(in_path))[0]
                lo_out=os.path.join(out_dir,base+'.pdf')
                if os.path.exists(lo_out) and lo_out!=out_path: shutil.move(lo_out,out_path)
            elif sx == tex:
                import shutil as _sh
                _sh.copy2(in_path, out_path)
            else: raise ValueError(f'Desteklenmeyen: {sx}→{tex}')
        PROGRESS[task_id].update({'status':'completed','progress':1.0})
    except Exception as e:
        PROGRESS[task_id].update({'status':'error','message':str(e)})

@app.route('/')
def index():
    return render_template_string(HTML_TEMPLATE, formats=FORMATS)

# ─── HTML (injected below) ────────────────────────────────────
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>gecelerieditor · Pro Converter</title>
<link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.0/css/all.min.css" rel="stylesheet">
<style>
:root{
  --bg:#0d0f1a;--s1:#131625;--s2:#191c2e;--s3:#202338;--s4:#282c42;
  --p:#8b5cf6;--p2:#7c3aed;--pa:rgba(139,92,246,.14);
  --c:#06b6d4;--ca:rgba(6,182,212,.13);
  --g:#10b981;--ga:rgba(16,185,129,.12);
  --r:#ef4444;--ra:rgba(239,68,68,.13);
  --y:#f59e0b;--ya:rgba(245,158,11,.12);
  --o:#f97316;--oa:rgba(249,115,22,.12);
  --t:#dde3f0;--t2:#8090b0;--t3:#454d6a;--t4:#282d44;
  --bd:#222640;--bd2:#343860;
  --sel:#f97316;
}
*{margin:0;padding:0;box-sizing:border-box;}
html,body{height:100%;overflow:hidden;}
body{font-family:'Segoe UI',system-ui,sans-serif;background:var(--bg);color:var(--t);display:flex;flex-direction:column;}
::-webkit-scrollbar{width:4px;height:4px;}
::-webkit-scrollbar-thumb{background:var(--bd2);border-radius:3px;}

/* ══ TOOLBAR ══════════════════════════════════════════════════ */
#tb{
  height:50px;flex-shrink:0;background:var(--s1);
  border-bottom:1px solid var(--bd);
  display:flex;align-items:center;gap:2px;
  padding:0 10px;z-index:80;
  box-shadow:0 2px 18px rgba(0,0,0,.45);
  overflow-x:auto;
}
#tb::-webkit-scrollbar{height:0;}
.tb-brand{display:flex;align-items:center;gap:8px;padding-right:12px;margin-right:4px;border-right:1px solid var(--bd2);flex-shrink:0;}
.tb-logo{width:30px;height:30px;background:linear-gradient(135deg,var(--p),var(--c));border-radius:7px;display:flex;align-items:center;justify-content:center;font-size:.95rem;box-shadow:0 0 14px rgba(139,92,246,.35);}
.tb-name b{font-size:.83rem;font-weight:800;letter-spacing:.04em;display:block;line-height:1.2;}
.tb-name span{font-size:.56rem;color:var(--t3);letter-spacing:.13em;text-transform:uppercase;}
.tb-div{width:1px;height:26px;background:var(--bd2);margin:0 5px;flex-shrink:0;}
.tb-grp{display:flex;align-items:center;gap:1px;flex-shrink:0;}

/* Icon button */
.ti{
  position:relative;width:38px;height:38px;border:none;
  background:transparent;border-radius:7px;
  color:var(--t2);font-size:.9rem;cursor:pointer;
  display:flex;align-items:center;justify-content:center;
  transition:all .13s;flex-shrink:0;border:1px solid transparent;
}
.ti:hover{background:var(--s3);color:var(--t);}
.ti.on{background:var(--pa);border-color:var(--p);color:var(--p);}
.ti:disabled{opacity:.22;cursor:not-allowed;}
.ti:disabled:hover{background:transparent;color:var(--t2);}
.ti.v-g:hover,.ti.v-g.on{background:var(--ga);border-color:var(--g);color:var(--g);}
.ti.v-r:hover,.ti.v-r.on{background:var(--ra);border-color:var(--r);color:var(--r);}
.ti.v-y:hover,.ti.v-y.on{background:var(--ya);border-color:var(--y);color:var(--y);}
.ti.v-c:hover,.ti.v-c.on{background:var(--ca);border-color:var(--c);color:var(--c);}
.ti.v-o:hover,.ti.v-o.on{background:var(--oa);border-color:var(--o);color:var(--o);}
/* tooltip */
.ti::after{content:attr(data-tip);position:absolute;top:calc(100% + 8px);left:50%;transform:translateX(-50%);background:var(--s1);border:1px solid var(--bd2);color:var(--t);font-size:.66rem;font-weight:600;white-space:nowrap;padding:4px 9px;border-radius:6px;pointer-events:none;opacity:0;transition:opacity .14s;z-index:9999;box-shadow:0 5px 18px rgba(0,0,0,.55);}
.ti:hover::after{opacity:1;}
.ti.tip-r::after{left:auto;right:0;transform:none;}
/* Convert pill */
.tb-pill{height:32px;padding:0 14px;gap:6px;border:none;border-radius:7px;color:#fff;font-size:.76rem;font-weight:800;cursor:pointer;display:flex;align-items:center;letter-spacing:.05em;transition:all .17s;flex-shrink:0;white-space:nowrap;}
.tb-pill.convert{background:linear-gradient(135deg,var(--p),#a78bfa);box-shadow:0 2px 14px rgba(139,92,246,.45);}
.tb-pill.convert:hover{transform:translateY(-1px);box-shadow:0 4px 22px rgba(139,92,246,.55);}
.tb-pill.convert:disabled{background:var(--s3);color:var(--t3);box-shadow:none;cursor:not-allowed;transform:none;}
.tb-pill.save{background:var(--ga);border:1px solid var(--g);color:var(--g);}
.tb-pill.save:hover{background:var(--g);color:#000;}
.tb-pill.save:disabled{opacity:.25;cursor:not-allowed;}
.tb-spacer{flex:1;}
/* ctx groups */
.tb-ctx{display:none;align-items:center;gap:1px;}
.tb-ctx.show{display:flex;}

/* ══ LAYOUT ═══════════════════════════════════════════════════ */
#layout{display:flex;flex:1;overflow:hidden;}

/* ══ LEFT PANEL ═══════════════════════════════════════════════ */
#leftPanel{
  width:200px;flex-shrink:0;background:var(--s1);
  border-right:1px solid var(--bd);
  display:flex;flex-direction:column;overflow:hidden;
}
/* Format targets */
#fmtPanel{flex:1;overflow-y:auto;padding:12px 0;}
.cat-sec{padding:0 10px;}
.cat-lbl{font-size:.59rem;font-weight:700;letter-spacing:.16em;text-transform:uppercase;color:var(--t3);margin-bottom:7px;padding-left:2px;display:flex;align-items:center;gap:5px;}
.fmt-grid{display:grid;grid-template-columns:1fr 1fr;gap:4px;margin-bottom:12px;}
.fmt-btn{background:var(--bg);border:1px solid var(--bd);padding:6px 2px;border-radius:6px;text-align:center;font-size:.68rem;font-weight:700;cursor:pointer;transition:all .13s;color:var(--t2);user-select:none;letter-spacing:.05em;}
.fmt-btn.off{opacity:.2;cursor:not-allowed;pointer-events:none;}
.fmt-btn:not(.off):not(.on):hover{background:var(--s3);color:var(--t);border-color:var(--bd2);}
.fmt-btn.on{background:var(--p);border-color:var(--p);color:#fff;box-shadow:0 0 10px rgba(139,92,246,.35);}

/* ══ TOOL PROPERTIES PANEL (right) ═══════════════════════════ */
#rightPanel{
  width:220px;flex-shrink:0;background:var(--s1);
  border-left:1px solid var(--bd);
  display:flex;flex-direction:column;overflow:hidden;
}
#rightPanel .rp-header{padding:11px 14px;border-bottom:1px solid var(--bd);font-size:.74rem;font-weight:700;color:var(--t2);letter-spacing:.06em;text-transform:uppercase;flex-shrink:0;}
#propsScroll{flex:1;overflow-y:auto;padding:12px;}
.prop-sec{margin-bottom:14px;}
.prop-lbl{font-size:.62rem;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--t3);margin-bottom:7px;}
.prop-row{display:flex;align-items:center;gap:7px;margin-bottom:8px;}
.prop-row label{font-size:.7rem;color:var(--t2);flex:1;}
.prop-row input[type=range]{flex:1;accent-color:var(--p);}
.prop-row .val{font-size:.7rem;font-weight:700;color:var(--p);min-width:28px;text-align:right;font-family:monospace;}
.prop-row input[type=color]{width:36px;height:26px;border:1px solid var(--bd2);border-radius:5px;background:var(--bg);cursor:pointer;padding:2px;}
.prop-row input[type=text]{flex:1;background:var(--bg);color:var(--t);border:1px solid var(--bd);border-radius:5px;padding:5px 7px;font-size:.74rem;outline:none;}
.prop-row input[type=text]:focus{border-color:var(--p);}
.prop-row input[type=number]{width:70px;background:var(--bg);color:var(--t);border:1px solid var(--bd);border-radius:5px;padding:5px 7px;font-size:.74rem;outline:none;}
.prop-row select{flex:1;background:var(--bg);color:var(--t);border:1px solid var(--bd);border-radius:5px;padding:5px 7px;font-size:.74rem;outline:none;}
.prop-btn{width:100%;padding:8px;border:none;border-radius:6px;background:var(--p);color:#fff;font-size:.74rem;font-weight:700;cursor:pointer;transition:all .15s;display:flex;align-items:center;justify-content:center;gap:6px;margin-bottom:6px;}
.prop-btn:hover{background:var(--p2);transform:translateY(-1px);}
.prop-btn.g{background:var(--g);}.prop-btn.g:hover{background:#0d9367;}
.prop-btn.r{background:var(--r);}.prop-btn.r:hover{background:#dc2626;}
.prop-btn.y{background:var(--y);color:#000;}.prop-btn.y:hover{background:#d97706;}
.prop-btn.c{background:var(--c);color:#000;}
.prop-btn:disabled{opacity:.3;cursor:not-allowed;transform:none;}

/* ══ CANVAS AREA ══════════════════════════════════════════════ */
#canvasArea{
  flex:1;display:flex;flex-direction:column;
  align-items:center;justify-content:flex-start;
  overflow:auto;background:var(--bg);
  position:relative;
  background-image:
    radial-gradient(ellipse at 30% 20%,rgba(139,92,246,.05) 0%,transparent 55%),
    radial-gradient(ellipse at 75% 75%,rgba(6,182,212,.04) 0%,transparent 45%);
}

/* Drop zone */
#dropzone{
  width:460px;max-width:90%;
  border:2px dashed var(--bd2);border-radius:18px;
  display:flex;flex-direction:column;align-items:center;justify-content:center;
  cursor:pointer;padding:52px 24px;margin:auto;
  transition:all .22s;background:rgba(19,22,37,.8);
  position:relative;overflow:hidden;
}
#dropzone::before{content:'';position:absolute;inset:0;background:radial-gradient(ellipse at 50% 0%,rgba(139,92,246,.07),transparent 55%);pointer-events:none;}
#dropzone:hover,#dropzone.over{border-color:var(--p);background:rgba(139,92,246,.06);box-shadow:0 0 0 1px var(--p),0 0 36px rgba(139,92,246,.08);}
.dz-ico{font-size:2.8rem;color:var(--p);margin-bottom:14px;animation:lev 3s ease-in-out infinite;}
@keyframes lev{0%,100%{transform:translateY(0)}50%{transform:translateY(-7px)}}
#dropzone h3{font-size:1.1rem;font-weight:700;margin-bottom:6px;}
#dropzone p{color:var(--t2);font-size:.8rem;}

/* Editor canvas wrapper */
#editorWrap{
  display:none;flex-direction:column;align-items:center;
  padding:20px;min-height:100%;width:100%;
}
/* File info bar */
#fileBar{
  width:100%;max-width:900px;flex-shrink:0;
  background:var(--s1);border:1px solid var(--bd);border-radius:10px;
  padding:10px 16px;display:flex;align-items:center;gap:12px;margin-bottom:14px;
}
.fb-ico{width:36px;height:36px;background:var(--s3);border:1px solid var(--bd2);border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:1.1rem;flex-shrink:0;}
.fb-det{flex:1;min-width:0;}
.fb-name{font-size:.85rem;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.fb-meta{font-size:.68rem;color:var(--t2);margin-top:2px;font-family:monospace;}
.fb-ext{padding:3px 9px;border-radius:5px;font-size:.64rem;font-weight:800;letter-spacing:.1em;background:var(--s3);border:1px solid var(--bd2);color:var(--t);flex-shrink:0;}
.fb-rm{width:28px;height:28px;background:none;border:1px solid var(--bd);border-radius:6px;cursor:pointer;color:var(--t2);display:flex;align-items:center;justify-content:center;font-size:.8rem;transition:all .13s;flex-shrink:0;}
.fb-rm:hover{border-color:var(--r);color:var(--r);}

/* Convert flow */
#convFlow{
  width:100%;max-width:900px;
  background:var(--s1);border:1px solid var(--bd);
  border-radius:10px;padding:9px 16px;
  display:flex;align-items:center;gap:9px;margin-bottom:14px;
}
.cf-src{padding:4px 10px;border-radius:5px;font-size:.72rem;font-weight:700;background:var(--s3);border:1px solid var(--bd2);color:var(--t);}
.cf-arr{flex:1;height:1px;background:linear-gradient(90deg,var(--bd),var(--p),var(--bd));position:relative;}
.cf-arr::after{content:'❯';position:absolute;left:50%;top:-9px;transform:translateX(-50%);color:var(--p);font-size:.7rem;}
.cf-tgt{padding:4px 10px;border-radius:5px;font-size:.72rem;font-weight:700;background:var(--pa);border:1px solid var(--p);color:var(--p);min-width:60px;text-align:center;}

/* Progress */
#progBar{
  width:100%;max-width:900px;
  background:var(--s1);border:1px solid var(--bd);
  border-radius:10px;padding:14px 18px;display:none;margin-bottom:14px;
}
.pb-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;}
.pb-lbl{font-size:.78rem;font-weight:700;}
.pb-pct{font-size:1.1rem;font-weight:800;color:var(--p);font-family:monospace;}
.pb-track{height:5px;background:var(--s3);border-radius:99px;overflow:hidden;}
.pb-fill{height:100%;background:linear-gradient(90deg,var(--p),var(--c));border-radius:99px;width:0%;transition:width .4s cubic-bezier(.22,1,.36,1);box-shadow:0 0 8px rgba(139,92,246,.5);}
.pb-sub{font-size:.68rem;color:var(--t2);margin-top:7px;display:flex;align-items:center;gap:6px;}
.sdot{width:5px;height:5px;border-radius:50%;}
.sdot.run{background:var(--p);animation:bl 1s infinite;}.sdot.ok{background:var(--g);}.sdot.err{background:var(--r);}
@keyframes bl{0%,100%{opacity:1}50%{opacity:.2}}

/* ══ MAIN CANVAS STAGE ════════════════════════════════════════ */
#stage{
  position:relative;
  width:100%;max-width:900px;
  background:var(--s2);
  border:1px solid var(--bd);border-radius:12px;
  overflow:hidden;cursor:default;
  min-height:200px;
}
#baseCanvas{display:block;width:100%;border-radius:12px;}
/* Overlay canvas (for selection handles, crop rect, etc.) */
#overlayCanvas{position:absolute;top:0;left:0;width:100%;height:100%;pointer-events:none;border-radius:12px;}

/* Draggable overlay elements */
.ov-el{
  position:absolute;user-select:none;cursor:move;
  border:1px solid transparent;border-radius:3px;
  transition:border-color .1s;
}
.ov-el:hover,.ov-el.sel{border-color:var(--sel);}
.ov-el.sel::before{content:'';position:absolute;inset:-4px;border:1px dashed var(--sel);border-radius:4px;pointer-events:none;}
/* Resize handle */
.ov-el .rh{
  position:absolute;right:-5px;bottom:-5px;
  width:10px;height:10px;background:var(--sel);
  border-radius:2px;cursor:se-resize;display:none;
}
.ov-el.sel .rh{display:block;}
/* Delete handle */
.ov-el .dh{
  position:absolute;top:-8px;right:-8px;
  width:16px;height:16px;background:var(--r);
  border-radius:50%;cursor:pointer;display:none;
  align-items:center;justify-content:center;
  font-size:.55rem;color:#fff;font-weight:700;border:1px solid rgba(0,0,0,.3);
}
.ov-el.sel .dh{display:flex;}
/* text overlay */
.ov-text{min-width:60px;min-height:20px;padding:2px 4px;white-space:pre;}
/* image overlay */
.ov-img img{width:100%;height:100%;display:block;object-fit:contain;}

/* PDF page nav */
#pdfNav{
  display:none;align-items:center;gap:10px;
  margin-top:10px;
}
.page-btn{width:30px;height:30px;background:var(--s2);border:1px solid var(--bd);border-radius:6px;color:var(--t2);cursor:pointer;display:flex;align-items:center;justify-content:center;font-size:.8rem;transition:all .13s;}
.page-btn:hover:not(:disabled){background:var(--p);color:#fff;border-color:var(--p);}
.page-btn:disabled{opacity:.3;cursor:not-allowed;}
#pageInfo{font-size:.75rem;color:var(--t2);font-family:monospace;}

/* Video specific */
#videoControls{
  display:none;width:100%;max-width:900px;
  background:var(--s1);border:1px solid var(--bd);
  border-radius:10px;padding:12px 16px;margin-top:10px;
}
.vc-row{display:flex;align-items:center;gap:10px;margin-bottom:6px;}
.vc-btn{width:32px;height:32px;background:var(--s3);border:1px solid var(--bd2);border-radius:7px;cursor:pointer;color:var(--t2);display:flex;align-items:center;justify-content:center;font-size:.85rem;transition:all .13s;flex-shrink:0;}
.vc-btn:hover{background:var(--p);color:#fff;border-color:var(--p);}
.vc-seek{flex:1;accent-color:var(--p);}
.vc-time{font-size:.7rem;color:var(--t2);font-family:monospace;white-space:nowrap;}

/* Audio specific */
#audioControls{
  display:none;width:100%;max-width:900px;
  background:var(--s1);border:1px solid var(--bd);
  border-radius:10px;padding:12px 16px;margin-top:10px;
}
#waveCanvas{width:100%;height:80px;border-radius:6px;background:#060810;display:block;cursor:pointer;}
.ac-row{display:flex;align-items:center;gap:10px;margin-top:8px;}

/* Toast */
.toast{position:fixed;bottom:18px;right:18px;background:var(--s2);border:1px solid var(--bd2);border-radius:10px;padding:10px 16px;font-size:.78rem;display:flex;align-items:center;gap:8px;z-index:600;box-shadow:0 8px 26px rgba(0,0,0,.55);animation:tin .2s ease;pointer-events:none;}
@keyframes tin{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:translateY(0)}}
.toast.ok{border-left:3px solid var(--g);}.toast.err{border-left:3px solid var(--r);}

/* Overlay / Modal */
.overlay{display:none;position:fixed;inset:0;background:rgba(0,0,0,.75);z-index:300;align-items:center;justify-content:center;backdrop-filter:blur(5px);}
.overlay.open{display:flex;}
.modal{background:var(--s1);border:1px solid var(--bd);border-radius:14px;padding:22px;width:400px;max-width:95vw;box-shadow:0 20px 55px rgba(0,0,0,.6);position:relative;}
.mt{font-size:.92rem;font-weight:800;display:flex;align-items:center;gap:9px;margin-bottom:16px;padding-bottom:12px;border-bottom:1px solid var(--bd);}
.mcx{position:absolute;top:12px;right:14px;background:none;border:none;color:var(--t2);font-size:.95rem;cursor:pointer;transition:color .13s;}
.mcx:hover{color:var(--t);}
.mfg{margin-bottom:11px;}
.mfg label{display:block;margin-bottom:5px;font-size:.68rem;color:var(--t2);font-weight:700;letter-spacing:.05em;text-transform:uppercase;}
.mfg input,.mfg select{width:100%;padding:8px 10px;background:var(--bg);color:var(--t);border:1px solid var(--bd);border-radius:6px;font-size:.78rem;outline:none;transition:border-color .13s;}
.mfg input:focus,.mfg select:focus{border-color:var(--p);}
.mbtn{width:100%;padding:11px;background:var(--p);color:#fff;border:none;border-radius:7px;font-size:.84rem;font-weight:700;cursor:pointer;transition:all .16s;display:flex;align-items:center;justify-content:center;gap:7px;margin-top:4px;}
.mbtn:hover{background:var(--p2);transform:translateY(-1px);}
.mbtn:disabled{opacity:.35;cursor:not-allowed;transform:none;}

#hiddenFile{display:none;}
</style>
</head>
<body>

<!-- ══════════════════════════════════════════════════════════
     TOOLBAR
══════════════════════════════════════════════════════════ -->
<div id="tb">
  <div class="tb-brand">
    <div class="tb-logo">🌙</div>
    <div class="tb-name"><b>gecelerieditor</b><span>pro</span></div>
  </div>

  <!-- FILE -->
  <div class="tb-grp">
    <button class="ti" data-tip="Dosya Aç  (Ctrl+O)" onclick="document.getElementById('hiddenFile').click()"><i class="fas fa-folder-open"></i></button>
    <button class="ti v-g" id="tbSave" disabled data-tip="Farklı Kaydet  (Ctrl+S)" onclick="saveResult()"><i class="fas fa-download"></i></button>
    <button class="ti v-r" data-tip="Sıfırla" onclick="resetAll()"><i class="fas fa-xmark"></i></button>
  </div>

  <div class="tb-div"></div>

  <!-- DÖNÜŞTÜR -->
  <div class="tb-grp">
    <button class="tb-pill convert" id="tbConvert" disabled onclick="startConversion()"><i class="fas fa-bolt"></i> DÖNÜŞTÜR</button>
  </div>

  <div class="tb-div"></div>

  <!-- GÖRÜNTÜ araçları -->
  <div class="tb-ctx" id="ctxImg">
    <button class="ti v-y" data-tip="Metin Ekle" onclick="addTextOverlay()"><i class="fas fa-font"></i></button>
    <button class="ti v-o" data-tip="Resim / Damga Ekle" onclick="document.getElementById('stampFile').click()"><i class="fas fa-image"></i></button>
    <div class="tb-div"></div>
    <button class="ti v-c" data-tip="Kırp (seçim alanı çiz)" id="tbCropMode" onclick="toggleCropMode()"><i class="fas fa-crop-alt"></i></button>
    <button class="ti" data-tip="Seçimi Uygula / Kırp" id="tbApplyCrop" disabled onclick="applyCrop()"><i class="fas fa-check"></i></button>
    <div class="tb-div"></div>
    <button class="ti" data-tip="90° Döndür" onclick="rotateProp(90)"><i class="fas fa-rotate-right"></i></button>
    <button class="ti" data-tip="Yatay Çevir" onclick="flipProp('h')"><i class="fas fa-left-right"></i></button>
    <button class="ti" data-tip="Dikey Çevir" onclick="flipProp('v')"><i class="fas fa-up-down"></i></button>
    <div class="tb-div"></div>
    <button class="ti v-y" data-tip="Filtreler &amp; Ayarlar" onclick="showProps('filters')"><i class="fas fa-sliders"></i></button>
  </div>

  <!-- VİDEO araçları -->
  <div class="tb-ctx" id="ctxVid">
    <button class="ti v-y" data-tip="Metin Ekle (Thumbnail)" onclick="addTextOverlay()"><i class="fas fa-font"></i></button>
    <button class="ti v-o" data-tip="Resim Ekle (Thumbnail)" onclick="document.getElementById('stampFile').click()"><i class="fas fa-image"></i></button>
    <div class="tb-div"></div>
    <button class="ti v-y" data-tip="Trim Ayarları" onclick="showProps('trim')"><i class="fas fa-scissors"></i></button>
    <button class="ti" data-tip="Çözünürlük &amp; Kırp" onclick="showProps('vidopts')"><i class="fas fa-sliders"></i></button>
  </div>

  <!-- SES araçları -->
  <div class="tb-ctx" id="ctxAud">
    <button class="ti v-y" data-tip="Trim Ayarları" onclick="showProps('trim')"><i class="fas fa-scissors"></i></button>
    <button class="ti" data-tip="Ses Kalitesi" onclick="showProps('audiofx')"><i class="fas fa-equalizer"></i></button>
    <button class="ti v-o" data-tip="Görsel Efekt (Ses→Video)" onclick="showProps('audbg');setTimeout(previewAudBg,120)"><i class="fas fa-film"></i></button>
  </div>

  <!-- BELGE araçları -->
  <div class="tb-ctx" id="ctxDoc">
    <button class="ti v-y" data-tip="Metin / Filigran Ekle" onclick="addTextOverlay()"><i class="fas fa-font"></i></button>
    <button class="ti v-o" data-tip="Resim / Logo / İmza Ekle" onclick="document.getElementById('stampFile').click()"><i class="fas fa-image"></i></button>
    <div class="tb-div"></div>
    <button class="ti v-r" data-tip="Seçili Elemanı Sil" id="tbDelEl" disabled onclick="deleteSelected()"><i class="fas fa-trash"></i></button>
    <div class="tb-div"></div>
    <button class="ti" data-tip="Önceki Sayfa" id="tbPrevPage" disabled onclick="changePage(-1)"><i class="fas fa-chevron-left"></i></button>
    <button class="ti" data-tip="Sonraki Sayfa" id="tbNextPage" disabled onclick="changePage(1)"><i class="fas fa-chevron-right"></i></button>
    <div class="tb-div"></div>
    <button class="ti v-g" data-tip="PDF Değişiklikleri Uygula &amp; İndir" onclick="applyAndDownloadPdf()"><i class="fas fa-file-arrow-down"></i></button>
  </div>

  <div class="tb-spacer"></div>
  <button class="tb-pill save" id="tbSave2" disabled onclick="saveResult()"><i class="fas fa-download"></i> Farklı Kaydet</button>
</div>

<input type="file" id="hiddenFile">
<input type="file" id="stampFile" accept="image/*" style="display:none">
<input type="file" id="bgVideoInput" accept="video/*" style="display:none">

<!-- ══════════════════════════════════════════════════════════
     LAYOUT
══════════════════════════════════════════════════════════ -->
<div id="layout">

  <!-- LEFT: format targets -->
  <div id="leftPanel">
    <div id="fmtPanel"></div>
  </div>

  <!-- CENTER: canvas editor -->
  <div id="canvasArea">

    <!-- DROP ZONE -->
    <div id="dropzone" onclick="document.getElementById('hiddenFile').click()">
      <div class="dz-ico"><i class="fas fa-cloud-upload-alt"></i></div>
      <h3>Dosyayı Sürükle &amp; Bırak</h3>
      <p>Görüntü · Video · Ses · PDF — Direkt editör ile açılır</p>
    </div>

    <!-- EDITOR WRAP -->
    <div id="editorWrap">

      <!-- File bar -->
      <div id="fileBar">
        <div class="fb-ico" id="fbIco"><i class="fas fa-file"></i></div>
        <div class="fb-det"><div class="fb-name" id="fbName">—</div><div class="fb-meta" id="fbMeta">—</div></div>
        <div class="fb-ext" id="fbExt">—</div>
        <button class="fb-rm" onclick="resetAll()"><i class="fas fa-times"></i></button>
      </div>

      <!-- Convert flow -->
      <div id="convFlow">
        <div class="cf-src" id="cfSrc">—</div>
        <div class="cf-arr"></div>
        <div class="cf-tgt" id="cfTgt">Format seçin →</div>
      </div>

      <!-- Progress -->
      <div id="progBar">
        <div class="pb-top"><div class="pb-lbl" id="pbLbl">İşleniyor...</div><div class="pb-pct" id="pbPct">0%</div></div>
        <div class="pb-track"><div class="pb-fill" id="pbFill"></div></div>
        <div class="pb-sub"><span class="sdot run" id="sdot"></span><span id="pbMsg">Hazırlanıyor...</span></div>
      </div>

      <!-- STAGE (canvas editor) -->
      <div id="stage">
        <canvas id="baseCanvas"></canvas>
        <canvas id="overlayCanvas"></canvas>
        <!-- Draggable overlay elements injected here -->
      </div>

      <!-- PDF page nav -->
      <div id="pdfNav">
        <button class="page-btn" id="prevPageBtn" onclick="changePage(-1)" disabled><i class="fas fa-chevron-left"></i></button>
        <span id="pageInfo">Sayfa 1 / 1</span>
        <button class="page-btn" id="nextPageBtn" onclick="changePage(1)" disabled><i class="fas fa-chevron-right"></i></button>
      </div>

      <!-- Video controls -->
      <div id="videoControls">
        <div class="vc-row">
          <button class="vc-btn" id="vcPlayBtn" onclick="vcTogglePlay()"><i class="fas fa-play"></i></button>
          <input type="range" class="vc-seek" id="vcSeek" value="0" min="0" step="0.1" oninput="vcSeek()">
          <span class="vc-time" id="vcTime">0:00 / 0:00</span>
        </div>
      </div>

      <!-- Audio controls -->
      <div id="audioControls">
        <canvas id="waveCanvas"></canvas>
        <div class="ac-row">
          <button class="vc-btn" id="acPlayBtn" onclick="acTogglePlay()"><i class="fas fa-play"></i></button>
          <input type="range" class="vc-seek" id="acSeek" value="0" min="0" step="0.1" oninput="acSeek()">
          <span class="vc-time" id="acTime">0:00 / 0:00</span>
        </div>
      </div>

    </div>
  </div>

  <!-- RIGHT: properties panel -->
  <div id="rightPanel">
    <div class="rp-header" id="rpHeader">Özellikler</div>
    <div id="propsScroll">

      <!-- SELECTED ELEMENT props -->
      <div class="prop-sec" id="propEl" style="display:none">
        <div class="prop-lbl" id="propElTitle">Seçili Eleman</div>
        <!-- Text-only props -->
        <div id="propElText">
          <div class="prop-row"><label>Metin</label><input type="text" id="pelText" oninput="updateSelText()"></div>
          <div class="prop-row"><label>Font Boyutu</label><input type="number" id="pelFontSize" value="24" min="8" max="200" oninput="updateSelStyle()"></div>
          <div class="prop-row"><label>Renk</label><input type="color" id="pelColor" value="#ffffff" oninput="updateSelStyle()"></div>
        </div>
        <!-- Image-only props -->
        <div id="propElImg" style="display:none">
          <div class="prop-row" style="font-size:.72rem;color:var(--t2);">Resim eklendi. Sürükleyerek yerini, köşeden boyutunu değiştirebilirsiniz.</div>
        </div>
        <!-- Common props -->
        <div class="prop-row"><label>Opaklık</label><input type="range" id="pelOpacity" min="0.1" max="1" step="0.05" value="1" oninput="rv('pelOpacityV',this.value);updateSelStyle()"><span class="val" id="pelOpacityV">1.0</span></div>
        <button class="prop-btn r" onclick="deleteSelected()"><i class="fas fa-trash"></i> Sil</button>
        <button class="prop-btn g" style="margin-top:4px" onclick="applyWithOverlaysDownload()"><i class="fas fa-download"></i> Uygula &amp; İndir</button>
      </div>

      <!-- FILTERS props -->
      <div class="prop-sec" id="propFilters" style="display:none">
        <div class="prop-lbl">Filtreler</div>
        <div class="prop-row"><label>Parlaklık</label><input type="range" id="fxBr" min=".1" max="3" step=".05" value="1" oninput="rv('fxBrV',this.value);liveFilter()"><span class="val" id="fxBrV">1.0</span></div>
        <div class="prop-row"><label>Kontrast</label><input type="range" id="fxCo" min=".1" max="3" step=".05" value="1" oninput="rv('fxCoV',this.value);liveFilter()"><span class="val" id="fxCoV">1.0</span></div>
        <div class="prop-row"><label>Doygunluk</label><input type="range" id="fxSa" min="0" max="3" step=".05" value="1" oninput="rv('fxSaV',this.value);liveFilter()"><span class="val" id="fxSaV">1.0</span></div>
        <div class="prop-row"><label>Keskinlik</label><input type="range" id="fxSh" min="0" max="3" step=".05" value="1" oninput="rv('fxShV',this.value);liveFilter()"><span class="val" id="fxShV">1.0</span></div>
        <div class="prop-row"><label>Filtre</label>
          <select id="fxFilter" onchange="liveFilter()">
            <option value="none">Yok</option>
            <option value="grayscale">Gri Tonlama</option>
            <option value="sepia">Sepya</option>
            <option value="invert">Renk Ters</option>
            <option value="blur">Bulanık</option>
            <option value="sharpen">Keskin</option>
            <option value="emboss">Emboss</option>
          </select>
        </div>
        <button class="prop-btn g" onclick="applyFiltersDownload()"><i class="fas fa-download"></i> Uygula &amp; İndir</button>
        <button class="prop-btn" onclick="resetFilters()"><i class="fas fa-undo"></i> Sıfırla</button>
      </div>

      <!-- TRIM props -->
      <div class="prop-sec" id="propTrim" style="display:none">
        <div class="prop-lbl">Trim</div>
        <div class="prop-row"><label>Başlangıç (sn)</label><input type="number" id="trimStart" placeholder="0" step="0.1" min="0"></div>
        <div class="prop-row"><label>Bitiş (sn)</label><input type="number" id="trimEnd" placeholder="son" step="0.1" min="0"></div>
      </div>

      <!-- VIDEO opts -->
      <div class="prop-sec" id="propVidopts" style="display:none">
        <div class="prop-lbl">Video Ayarları</div>
        <div class="prop-row"><label>Çözünürlük</label>
          <select id="videoRes">
            <option value="original">Orijinal</option>
            <option value="2160">4K 2160p</option>
            <option value="1080">Full HD 1080p</option>
            <option value="720">HD 720p</option>
            <option value="480">480p</option>
          </select>
        </div>
        <div class="prop-row"><label>Kırp Oranı</label>
          <select id="cropMode">
            <option value="none">Orijinal</option>
            <option value="1:1">1:1 Kare</option>
            <option value="9:16">9:16 Dikey</option>
            <option value="16:9">16:9 Yatay</option>
            <option value="4:3">4:3</option>
          </select>
        </div>
      </div>

      <!-- AUDIO FX -->
      <div class="prop-sec" id="propAudfx" style="display:none">
        <div class="prop-lbl">Ses Kalitesi</div>
        <div class="prop-row"><label>Bit Rate</label>
          <select id="audioBitrate">
            <option value="">Otomatik</option>
            <option value="320k">320 kbps</option>
            <option value="256k">256 kbps</option>
            <option value="192k">192 kbps</option>
            <option value="128k">128 kbps</option>
            <option value="64k">64 kbps</option>
          </select>
        </div>
        <div class="prop-row"><label>Kanal</label>
          <select id="audioChannels">
            <option value="">Orijinal</option>
            <option value="2">Stereo</option>
            <option value="1">Mono</option>
          </select>
        </div>
      </div>

      <!-- AUDIO BG -->
      <div class="prop-sec" id="propAudbg" style="display:none">
        <div class="prop-lbl">Görsel Efekt (Ses→Video)</div>
        <div class="prop-row"><label>Tema</label>
          <select id="audioVisual" onchange="previewAudBg()">
            <option value="bars_purple">🟣 Neon Mor Çubuklar</option>
            <option value="bars_cyan">🩵 Neon Cyan Çubuklar</option>
            <option value="wave_green">💚 Yeşil Dalga</option>
            <option value="circles">🔵 Pulsing Halkalar</option>
            <option value="fire">🔥 Ateş Çubukları</option>
            <option value="black">⬛ Siyah Ekran</option>
            <option value="bg_video">🎬 Arka Plan Videosu (Loop)</option>
          </select>
        </div>
        <div id="bgVideoRow" style="display:none">
          <div class="prop-row" style="flex-direction:column;align-items:flex-start;gap:5px">
            <label>Arka Plan Videosu</label>
            <div style="font-size:.66rem;color:var(--t3);line-height:1.5">Ses süresi boyunca döngüsel olarak oynatılır.</div>
            <button class="prop-btn" style="width:100%;margin-top:2px" onclick="document.getElementById('bgVideoInput').click()">
              <i class="fas fa-video"></i> Video Seç
            </button>
            <div id="bgVideoName" style="font-size:.66rem;color:var(--t2);font-family:monospace;margin-top:2px"></div>
          </div>
        </div>
        <div id="audBgPreview" style="margin-top:8px;border-radius:8px;overflow:hidden;background:#060810;height:80px;display:flex;align-items:center;justify-content:center">
          <canvas id="audBgCanvas" width="220" height="80" style="display:block"></canvas>
        </div>
      </div>

      <!-- Resize section always visible when image/pdf loaded -->
      <div class="prop-sec" id="propResize" style="display:none">
        <div class="prop-lbl">Boyutlandır</div>
        <div class="prop-row"><label>Genişlik</label><input type="number" id="rsW" placeholder="px" min="1"></div>
        <div class="prop-row"><label>Yükseklik</label><input type="number" id="rsH" placeholder="px" min="1"></div>
        <div class="prop-row"><label>Önayar</label>
          <select id="rsPreset" onchange="fillResPreset()">
            <option value="">—</option>
            <option value="3840,2160">4K</option>
            <option value="1920,1080">Full HD</option>
            <option value="1280,720">HD 720p</option>
            <option value="1080,1080">Kare 1080</option>
            <option value="1080,1920">Story</option>
            <option value="800,600">Web</option>
            <option value="512,512">AI 512</option>
          </select>
        </div>
        <button class="prop-btn g" onclick="applyResizeDownload()"><i class="fas fa-expand-arrows-alt"></i> Uygula &amp; İndir</button>
      </div>

    </div>
  </div>
</div>

<!-- ══════════════════════════════════════════════════════════
     JAVASCRIPT
══════════════════════════════════════════════════════════ -->
<script>
// ─── GLOBALS ─────────────────────────────────────────────
const FMTS = {{ formats | tojson }};
let currentFile=null, currentType='', selectedExt='', finalTaskId='', sessionId='';
let pageCount=1, currentPage=0;
let pdfW=595, pdfH=842;
let cropMode=false, cropSel={x:0,y:0,w:0,h:0}, cropDragging=false, cropSX=0, cropSY=0;
let selectedEl=null;
let videoEl=null, audioEl=null;
let waveData=[];
let origImgW=0, origImgH=0;
let filterCanvas=null, filterCtx=null, origImageData=null;
let elCounter=0;

// Per-page overlay store: pageStore[pageNum] = {overlays: [...serialized], canvas_w, canvas_h}
// Also used for single-page types (key=0)
const pageStore = {};
let canvasW=0, canvasH=0; // current canvas dimensions

// ICONS
const ICONS={
  '.jpg':'fa-image','.jpeg':'fa-image','.png':'fa-image','.webp':'fa-image',
  '.bmp':'fa-image','.gif':'fa-image','.tiff':'fa-image',
  '.mp4':'fa-film','.avi':'fa-film','.mkv':'fa-film','.mov':'fa-film','.webm':'fa-film','.flv':'fa-film',
  '.mp3':'fa-music','.wav':'fa-music','.flac':'fa-music','.ogg':'fa-music','.m4a':'fa-music','.aac':'fa-music',
  '.pdf':'fa-file-pdf','.docx':'fa-file-word',
};
const CATICONS={'Görüntü':'fa-image','Video':'fa-film','Ses':'fa-music','Belge':'fa-file-alt'};

// ─── SIDEBAR BUILD ────────────────────────────────────────
(function(){
  const sb=document.getElementById('fmtPanel');
  for(const [cat,exts] of Object.entries(FMTS)){
    const sec=document.createElement('div'); sec.className='cat-sec';
    sec.innerHTML=`<div class="cat-lbl"><i class="fas ${CATICONS[cat]}"></i>${cat}</div>
      <div class="fmt-grid">${exts.map(e=>`<div class="fmt-btn off" data-ext="${e}" onclick="selExt('${e}')">${e.replace('.','').toUpperCase()}</div>`).join('')}</div>`;
    sb.appendChild(sec);
  }
})();

// ─── FILE HANDLING ────────────────────────────────────────
const dz=document.getElementById('dropzone');
dz.addEventListener('dragover',e=>{e.preventDefault();dz.classList.add('over');});
dz.addEventListener('dragleave',()=>dz.classList.remove('over'));
dz.addEventListener('drop',e=>{e.preventDefault();dz.classList.remove('over');if(e.dataTransfer.files[0])handleFile(e.dataTransfer.files[0]);});
document.getElementById('hiddenFile').addEventListener('change',e=>{if(e.target.files[0])handleFile(e.target.files[0]);});
document.getElementById('stampFile').addEventListener('change',e=>{if(e.target.files[0])addImageOverlay(e.target.files[0]);});

function fmtSz(b){if(b<1024)return b+' B';if(b<1048576)return (b/1024).toFixed(1)+' KB';return (b/1048576).toFixed(1)+' MB';}

async function handleFile(file){
  currentFile=file;
  const ext='.'+file.name.split('.').pop().toLowerCase();
  currentType='';
  let targets=[];
  for(const[cat,exts]of Object.entries(FMTS)){
    if(exts.includes(ext)){
      currentType=cat;
      if(cat==='Görüntü'){targets=[...exts];if(!targets.includes('.pdf'))targets.push('.pdf');}
      else if(cat==='Video'){targets=[...exts,...FMTS['Ses']];}
      else if(cat==='Ses'){targets=[...exts,...FMTS['Video']];}
      else if(cat==='Belge'){targets=ext==='.pdf'?['.pdf','.docx']:['.pdf','.docx'];}
      break;
    }
  }
  if(!currentType){toast('Bu format desteklenmiyor.','err');return;}

  // sidebar
  document.querySelectorAll('.fmt-btn').forEach(b=>{b.classList.remove('on');b.classList.toggle('off',!targets.includes(b.dataset.ext));});
  selectedExt='';

  // file info
  const ic=ICONS[ext]||'fa-file';
  document.getElementById('fbIco').innerHTML=`<i class="fas ${ic}"></i>`;
  document.getElementById('fbName').textContent=file.name;
  document.getElementById('fbMeta').textContent=fmtSz(file.size)+' · '+currentType;
  document.getElementById('fbExt').textContent=ext.replace('.','').toUpperCase();

  // show editor
  document.getElementById('dropzone').style.display='none';
  document.getElementById('editorWrap').style.display='flex';
  document.getElementById('convFlow').style.display='flex';
  document.getElementById('cfSrc').textContent=ext.replace('.','').toUpperCase();
  document.getElementById('cfTgt').textContent='Format Seçin';
  document.getElementById('tbConvert').disabled=true;
  document.getElementById('tbSave').disabled=true;
  document.getElementById('tbSave2').disabled=true;
  document.getElementById('progBar').style.display='none';
  document.getElementById('videoControls').style.display='none';
  document.getElementById('audioControls').style.display='none';
  document.getElementById('pdfNav').style.display='none';

  // clear overlays
  clearAllOverlays();
  exitCropMode();

  // context toolbar
  document.querySelectorAll('.tb-ctx').forEach(el=>el.classList.remove('show'));
  const ctxMap={'Görüntü':'ctxImg','Video':'ctxVid','Ses':'ctxAud','Belge':'ctxDoc'};
  if(ctxMap[currentType]) document.getElementById(ctxMap[currentType]).classList.add('show');

  // hide all prop sections, show type-relevant
  ['propEl','propFilters','propTrim','propVidopts','propAudfx','propAudbg','propResize'].forEach(id=>{
    const el=document.getElementById(id); if(el) el.style.display='none';
  });
  if(currentType==='Görüntü'){
    document.getElementById('propFilters').style.display='block';
    document.getElementById('propResize').style.display='block';
  } else if(currentType==='Video'){
    document.getElementById('propTrim').style.display='block';
    document.getElementById('propVidopts').style.display='block';
  } else if(currentType==='Ses'){
    document.getElementById('propTrim').style.display='block';
    document.getElementById('propAudfx').style.display='block';
    document.getElementById('propAudbg').style.display='block';
    setTimeout(()=>previewAudBg(),150);
  } else if(currentType==='Belge'){
    document.getElementById('propResize').style.display='block';
  }

  // upload to server for session
  const form=new FormData(); form.append('file',file);
  try{
    const res=await fetch('/session/upload',{method:'POST',body:form});
    const data=await res.json();
    sessionId=data.session_id;

    if(currentType==='Görüntü'){
      loadImagePreview(data);
    } else if(currentType==='Belge' && ext==='.pdf'){
      pageCount=data.page_count||1;
      currentPage=0;
      pdfW=data.pdf_w||595; pdfH=data.pdf_h||842;
      loadPdfPage(data);
    } else if(currentType==='Video'){
      loadVideoPreview(data);
    } else if(currentType==='Ses'){
      loadAudioPreview(data);
    }
  }catch(e){toast('Önizleme yüklenemedi: '+e.message,'err');}
}

// ─── IMAGE PREVIEW ────────────────────────────────────────
function loadImagePreview(data){
  origImgW=data.orig_w; origImgH=data.orig_h;
  const img=new Image();
  img.onload=()=>{
    const stage=document.getElementById('stage');
    const maxW=stage.clientWidth||800;
    const scale=Math.min(1, maxW/data.preview_w);
    const cw=Math.round(data.preview_w*scale);
    const ch=Math.round(data.preview_h*scale);
    setCanvas(cw,ch);
    const bc=document.getElementById('baseCanvas');
    const ctx=bc.getContext('2d');
    ctx.drawImage(img,0,0,cw,ch);
    filterCanvas=bc; filterCtx=ctx;
    // store original pixels
    origImageData=ctx.getImageData(0,0,cw,ch);
  };
  img.src=data.preview;
}

// ─── PDF PREVIEW ──────────────────────────────────────────
function loadPdfPage(data){
  const pn=data.page??currentPage;
  currentPage=pn;
  pdfW=data.pdf_w||pdfW; pdfH=data.pdf_h||pdfH;
  const img=new Image();
  img.onload=function(){
    const stage=document.getElementById('stage');
    const maxW=stage.clientWidth||800;
    const scale=Math.min(1, maxW/data.preview_w);
    const cw=Math.round(data.preview_w*scale);
    const ch=Math.round(data.preview_h*scale);
    setCanvas(cw,ch);
    const ctx=document.getElementById('baseCanvas').getContext('2d');
    ctx.drawImage(img,0,0,cw,ch);
    restorePageOverlays(pn);
  };
  img.src=data.preview;
  // page nav
  const nav=document.getElementById('pdfNav');
  nav.style.display='flex';
  document.getElementById('pageInfo').textContent=`Sayfa ${currentPage+1} / ${pageCount}`;
  document.getElementById('tbPrevPage').disabled=currentPage<=0;
  document.getElementById('tbNextPage').disabled=currentPage>=pageCount-1;
  document.getElementById('prevPageBtn').disabled=currentPage<=0;
  document.getElementById('nextPageBtn').disabled=currentPage>=pageCount-1;
}

async function changePage(delta){
  const newPage=currentPage+delta;
  if(newPage<0||newPage>=pageCount) return;
  saveCurrentPageOverlays();           // SAVE current page overlays before switching
  clearAllOverlays();                  // remove DOM elements
  const res=await fetch(`/session/${sessionId}/pdf_page/${newPage}`);
  const data=await res.json();
  loadPdfPage(data);
  // page will restore overlays after canvas is set (done inside loadPdfPage)
}

// Save current DOM overlays into pageStore for currentPage
function saveCurrentPageOverlays(){
  if(currentType!=='Belge' && currentType!=='Görüntü' && currentType!=='Video') return;
  pageStore[currentPage]={
    overlays: collectOverlays(),
    canvas_w: canvasW,
    canvas_h: canvasH
  };
}

// Restore overlays from pageStore for a given page
function restorePageOverlays(pageNum){
  const stored=pageStore[pageNum];
  if(!stored||!stored.overlays||!stored.overlays.length) return;
  stored.overlays.forEach(ov=>{
    if(ov.type==='text'){
      const id='ov_'+(++elCounter);
      const el=document.createElement('div');
      el.className='ov-el ov-text'; el.id=id;
      el.style.left=ov.x+'px'; el.style.top=ov.y+'px';
      el.style.fontSize=(ov.fontSize||24)+'px';
      el.style.color=ov.color||'#ffffff';
      el.style.opacity=ov.opacity||1;
      el.style.fontWeight='700';
      el.style.textShadow='0 0 6px rgba(0,0,0,.8)';
      el.dataset.type='text'; el.dataset.color=ov.color||'#ffffff';
      el.dataset.fontSize=ov.fontSize||24; el.dataset.opacity=ov.opacity||1;
      // Use text node + element children cleanly
      const tn=document.createTextNode(ov.text||'Metin');
      el.appendChild(tn);
      const rh=document.createElement('div'); rh.className='rh'; el.appendChild(rh);
      const dh=document.createElement('div'); dh.className='dh'; dh.textContent='✕';
      dh.onclick=(()=>{const eid=id;return()=>deleteEl(eid);})();
      el.appendChild(dh);
      document.getElementById('stage').appendChild(el);
      makeDraggable(el); makeResizable(el);
      el.addEventListener('click',e=>{e.stopPropagation();selectEl(el);});
    } else if(ov.type==='image' && ov.src){
      const id='ov_'+(++elCounter);
      const el=document.createElement('div');
      el.className='ov-el ov-img'; el.id=id;
      el.style.left=ov.x+'px'; el.style.top=ov.y+'px';
      el.style.width=(ov.w||120)+'px'; el.style.height=(ov.h||120)+'px';
      el.style.opacity=ov.opacity||1;
      el.dataset.type='image'; el.dataset.src=ov.src; el.dataset.opacity=ov.opacity||1;
      el.innerHTML=`<img src="${ov.src}" style="width:100%;height:100%;object-fit:contain;display:block;pointer-events:none;">
        <div class="rh"></div><div class="dh" onclick="deleteEl('${id}')">✕</div>`;
      document.getElementById('stage').appendChild(el);
      makeDraggable(el); makeResizable(el);
      el.addEventListener('click',e=>{e.stopPropagation();selectEl(el);});
    }
  });
}

// ─── VIDEO PREVIEW ────────────────────────────────────────
function loadVideoPreview(data){
  if(data.preview){
    const img=new Image();
    img.onload=()=>{
      const stage=document.getElementById('stage');
      const maxW=stage.clientWidth||800;
      const scale=Math.min(1, maxW/img.width, 500/img.height);
      const cw=Math.round(img.width*scale), ch=Math.round(img.height*scale);
      setCanvas(cw,ch);
      const ctx=document.getElementById('baseCanvas').getContext('2d');
      ctx.drawImage(img,0,0,cw,ch);
    };
    img.src=data.preview;
  }
  // inline video player
  const vc=document.getElementById('videoControls');
  vc.style.display='block';
  if(videoEl){videoEl.pause();videoEl=null;}
  videoEl=document.createElement('video');
  videoEl.src=URL.createObjectURL(currentFile);
  videoEl.preload='metadata';
  const dur=data.duration||0;
  document.getElementById('vcSeek').max=dur;
  videoEl.addEventListener('timeupdate',()=>{
    document.getElementById('vcSeek').value=videoEl.currentTime;
    document.getElementById('vcTime').textContent=fmtT(videoEl.currentTime)+' / '+fmtT(dur);
    // draw current frame
    if(videoEl.readyState>=2){
      const bc=document.getElementById('baseCanvas');
      bc.getContext('2d').drawImage(videoEl,0,0,bc.width,bc.height);
    }
  });
  videoEl.addEventListener('ended',()=>{document.getElementById('vcPlayBtn').innerHTML='<i class="fas fa-play"></i>';});
}
function vcTogglePlay(){
  if(!videoEl) return;
  if(videoEl.paused){videoEl.play();document.getElementById('vcPlayBtn').innerHTML='<i class="fas fa-pause"></i>';}
  else{videoEl.pause();document.getElementById('vcPlayBtn').innerHTML='<i class="fas fa-play"></i>';}
}
function vcSeek(){if(videoEl) videoEl.currentTime=document.getElementById('vcSeek').value;}

// ─── AUDIO PREVIEW ────────────────────────────────────────
function loadAudioPreview(data){
  waveData=data.waveform||[];
  drawWaveform(0);
  const vc=document.getElementById('audioControls');
  vc.style.display='block';
  if(audioEl){audioEl.pause();audioEl=null;}
  audioEl=new Audio(); audioEl.src=URL.createObjectURL(currentFile);
  const dur=data.duration||0;
  document.getElementById('acSeek').max=dur;
  audioEl.addEventListener('timeupdate',()=>{
    document.getElementById('acSeek').value=audioEl.currentTime;
    document.getElementById('acTime').textContent=fmtT(audioEl.currentTime)+' / '+fmtT(dur);
    drawWaveform(audioEl.currentTime/dur);
  });
  audioEl.addEventListener('ended',()=>{document.getElementById('acPlayBtn').innerHTML='<i class="fas fa-play"></i>';});
  // Big canvas waveform placeholder
  const stage=document.getElementById('stage');
  const maxW=stage.clientWidth||800;
  setCanvas(maxW, 200);
  drawWaveformBig();
}
function acTogglePlay(){
  if(!audioEl) return;
  if(audioEl.paused){audioEl.play();document.getElementById('acPlayBtn').innerHTML='<i class="fas fa-pause"></i>';}
  else{audioEl.pause();document.getElementById('acPlayBtn').innerHTML='<i class="fas fa-play"></i>';}
}
function acSeek(){if(audioEl) audioEl.currentTime=parseFloat(document.getElementById('acSeek').value);}

function drawWaveformBig(){
  const bc=document.getElementById('baseCanvas');
  const ctx=bc.getContext('2d');
  const W=bc.width, H=bc.height;
  ctx.fillStyle='#060810'; ctx.fillRect(0,0,W,H);
  if(!waveData.length) return;
  const bw=W/waveData.length;
  waveData.forEach((v,i)=>{
    const bh=v*H*0.85;
    const hue=220+i*(80/waveData.length);
    ctx.fillStyle=`hsl(${hue},75%,55%)`;
    ctx.fillRect(i*bw, H/2-bh/2, Math.max(1,bw-1), bh);
  });
}
function drawWaveform(progress){
  const canvas=document.getElementById('waveCanvas');
  const ctx=canvas.getContext('2d');
  const W=canvas.offsetWidth||400; canvas.width=W;
  const H=canvas.height;
  ctx.fillStyle='#060810'; ctx.fillRect(0,0,W,H);
  if(!waveData.length) return;
  const bw=W/waveData.length;
  const playedIdx=Math.floor(progress*waveData.length);
  waveData.forEach((v,i)=>{
    const bh=v*H*0.85;
    ctx.fillStyle=i<playedIdx?'#8b5cf6':'#3a4060';
    ctx.fillRect(i*bw, H/2-bh/2, Math.max(1,bw-1), bh);
  });
}

// ─── CANVAS HELPERS ───────────────────────────────────────
function setCanvas(w,h){
  canvasW=w; canvasH=h;
  const bc=document.getElementById('baseCanvas');
  const oc=document.getElementById('overlayCanvas');
  bc.width=w; bc.height=h;
  bc.style.width=w+'px'; bc.style.height=h+'px';
  oc.width=w; oc.height=h;
  oc.style.width=w+'px'; oc.style.height=h+'px';
  document.getElementById('stage').style.width=w+'px';
}

// ─── OVERLAY ELEMENTS (draggable/resizable) ───────────────
function addTextOverlay(){
  const id='ov_'+(++elCounter);
  const stage=document.getElementById('stage');
  const stageRect=stage.getBoundingClientRect();
  const el=document.createElement('div');
  el.className='ov-el ov-text'; el.id=id;
  el.style.cssText=`left:60px;top:60px;font-size:24px;color:#ffffff;font-weight:700;text-shadow:0 0 6px rgba(0,0,0,.8);`;
  el.textContent='Metin'; el.dataset.type='text';
  el.dataset.color='#ffffff'; el.dataset.fontSize='24'; el.dataset.opacity='1';
  el.innerHTML='Metin<div class="rh"></div><div class="dh" onclick="deleteEl(\''+id+'\')">✕</div>';
  stage.appendChild(el);
  makeDraggable(el);
  makeResizable(el);
  el.addEventListener('click',e=>{e.stopPropagation();selectEl(el);});
  selectEl(el);
}

function addImageOverlay(file){
  const id='ov_'+(++elCounter);
  const stage=document.getElementById('stage');
  const reader=new FileReader();
  reader.onload=e=>{
    const el=document.createElement('div');
    el.className='ov-el ov-img'; el.id=id;
    el.style.cssText='left:80px;top:80px;width:120px;height:120px;';
    el.dataset.type='image'; el.dataset.src=e.target.result;
    {
      const imgTag=document.createElement('img');
      imgTag.src=e.target.result; imgTag.style.cssText='width:100%;height:100%;object-fit:contain;display:block;pointer-events:none;';
      el.appendChild(imgTag);
      const rh2=document.createElement('div'); rh2.className='rh'; el.appendChild(rh2);
      const dh2=document.createElement('div'); dh2.className='dh'; dh2.textContent='✕';
      dh2.onclick=(()=>{const eid=id;return()=>deleteEl(eid);})();
      el.appendChild(dh2);
    }
    stage.appendChild(el);
    makeDraggable(el);
    makeResizable(el);
    el.addEventListener('click',ev=>{ev.stopPropagation();selectEl(el);});
    selectEl(el);
  };
  reader.readAsDataURL(file);
}

function makeDraggable(el){
  let ox=0,oy=0,ex=0,ey=0;
  const header=el;
  header.addEventListener('mousedown',e=>{
    if(e.target.classList.contains('rh')||e.target.classList.contains('dh')) return;
    e.preventDefault();
    ex=e.clientX; ey=e.clientY;
    document.addEventListener('mousemove',drag);
    document.addEventListener('mouseup',()=>{document.removeEventListener('mousemove',drag);},{once:true});
    function drag(e2){
      const dx=e2.clientX-ex, dy=e2.clientY-ey;
      ex=e2.clientX; ey=e2.clientY;
      el.style.left=(el.offsetLeft+dx)+'px';
      el.style.top=(el.offsetTop+dy)+'px';
    }
  });
}

function makeResizable(el){
  const rh=el.querySelector('.rh');
  if(!rh) return;
  rh.addEventListener('mousedown',e=>{
    e.preventDefault(); e.stopPropagation();
    let sx=e.clientX, sy=e.clientY;
    const sw=el.offsetWidth, sh=el.offsetHeight;
    document.addEventListener('mousemove',drag);
    document.addEventListener('mouseup',()=>document.removeEventListener('mousemove',drag),{once:true});
    function drag(e2){
      const nw=Math.max(40, sw+(e2.clientX-sx));
      const nh=Math.max(20, sh+(e2.clientY-sy));
      el.style.width=nw+'px'; el.style.height=nh+'px';
    }
  });
}

function selectEl(el){
  document.querySelectorAll('.ov-el').forEach(e=>e.classList.remove('sel'));
  if(!el){
    selectedEl=null;
    document.getElementById('propEl').style.display='none';
    return;
  }
  el.classList.add('sel'); selectedEl=el;
  document.getElementById('propEl').style.display='block';
  document.getElementById('tbDelEl').disabled=false;
  const isText = el.dataset.type==='text';
  document.getElementById('propElText').style.display = isText ? 'block' : 'none';
  document.getElementById('propElImg').style.display  = isText ? 'none'  : 'block';
  document.getElementById('propElTitle').textContent  = isText ? 'Metin Elemanı' : 'Resim Elemanı';
  if(isText){
    // get text node (first child before the handles)
    const txtNode = Array.from(el.childNodes).find(n=>n.nodeType===3);
    document.getElementById('pelText').value = txtNode ? txtNode.textContent : (el.dataset.textContent||'');
    document.getElementById('pelFontSize').value=parseInt(el.style.fontSize)||24;
    document.getElementById('pelColor').value=el.dataset.color||'#ffffff';
  }
  document.getElementById('pelOpacity').value=el.dataset.opacity||1;
  document.getElementById('pelOpacityV').textContent=parseFloat(el.dataset.opacity||1).toFixed(2);
}
// click on stage background deselects
document.getElementById('stage').addEventListener('click',e=>{
  if(e.target.id==='stage'||e.target.id==='baseCanvas'||e.target.id==='overlayCanvas') selectEl(null);
});

function updateSelText(){
  if(!selectedEl||selectedEl.dataset.type!=='text') return;
  const txt=document.getElementById('pelText').value;
  // find the first text node (not element node)
  const txtNode = Array.from(selectedEl.childNodes).find(n=>n.nodeType===3);
  if(txtNode) txtNode.textContent=txt;
  else selectedEl.dataset.textContent=txt;
}
function updateSelStyle(){
  if(!selectedEl) return;
  const fs=document.getElementById('pelFontSize').value;
  const col=document.getElementById('pelColor').value;
  const op=document.getElementById('pelOpacity').value;
  selectedEl.dataset.color=col; selectedEl.dataset.opacity=op; selectedEl.dataset.fontSize=fs;
  if(selectedEl.dataset.type==='text'){
    selectedEl.style.fontSize=fs+'px';
    selectedEl.style.color=col;
    selectedEl.style.opacity=op;
  } else {
    selectedEl.style.opacity=op;
  }
}
function deleteEl(id){
  const el=document.getElementById(id);
  if(el) el.remove();
  if(selectedEl&&selectedEl.id===id){selectedEl=null;document.getElementById('propEl').style.display='none';document.getElementById('tbDelEl').disabled=true;}
}
function deleteSelected(){if(selectedEl) deleteEl(selectedEl.id);}
function clearAllOverlays(){
  document.querySelectorAll('.ov-el').forEach(e=>e.remove());
  selectedEl=null;
  document.getElementById('propEl').style.display='none';
  document.getElementById('tbDelEl').disabled=true;
}

// ─── CROP MODE ────────────────────────────────────────────
function toggleCropMode(){
  if(!currentFile||currentType!=='Görüntü') return;
  cropMode=!cropMode;
  document.getElementById('tbCropMode').classList.toggle('on',cropMode);
  document.getElementById('stage').style.cursor=cropMode?'crosshair':'default';
  document.getElementById('tbApplyCrop').disabled=!cropMode;
  if(!cropMode){clearCropRect();exitCropMode();}
}
function exitCropMode(){cropMode=false;document.getElementById('tbCropMode').classList.remove('on');document.getElementById('tbApplyCrop').disabled=true;document.getElementById('stage').style.cursor='default';clearCropRect();}

const stage=document.getElementById('stage');
stage.addEventListener('mousedown',e=>{
  if(!cropMode) return;
  const r=stage.getBoundingClientRect();
  cropSX=e.clientX-r.left; cropSY=e.clientY-r.top;
  cropSel={x:cropSX,y:cropSY,w:0,h:0}; cropDragging=true;
});
stage.addEventListener('mousemove',e=>{
  if(!cropMode||!cropDragging) return;
  const r=stage.getBoundingClientRect();
  const mx=e.clientX-r.left, my=e.clientY-r.top;
  cropSel={x:Math.min(cropSX,mx),y:Math.min(cropSY,my),w:Math.abs(mx-cropSX),h:Math.abs(my-cropSY)};
  drawCropRect();
});
stage.addEventListener('mouseup',()=>{cropDragging=false;});

function drawCropRect(){
  const oc=document.getElementById('overlayCanvas');
  const ctx=oc.getContext('2d');
  ctx.clearRect(0,0,oc.width,oc.height);
  if(cropSel.w<2||cropSel.h<2) return;
  ctx.fillStyle='rgba(0,0,0,.45)';
  ctx.fillRect(0,0,oc.width,oc.height);
  ctx.clearRect(cropSel.x,cropSel.y,cropSel.w,cropSel.h);
  ctx.strokeStyle='#f97316'; ctx.lineWidth=2;
  ctx.strokeRect(cropSel.x,cropSel.y,cropSel.w,cropSel.h);
  // corner handles
  const hs=8;
  [[cropSel.x,cropSel.y],[cropSel.x+cropSel.w,cropSel.y],[cropSel.x,cropSel.y+cropSel.h],[cropSel.x+cropSel.w,cropSel.y+cropSel.h]].forEach(([hx,hy])=>{
    ctx.fillStyle='#f97316'; ctx.fillRect(hx-hs/2,hy-hs/2,hs,hs);
  });
}
function clearCropRect(){const oc=document.getElementById('overlayCanvas');oc.getContext('2d').clearRect(0,0,oc.width,oc.height);}

async function applyCrop(){
  if(!currentFile||!sessionId) return;
  if(cropSel.w<4||cropSel.h<4){toast('Seçim alanı çok küçük.','err');return;}
  const bc=document.getElementById('baseCanvas');
  const res=await fetch('/session/'+sessionId+'/img_apply',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({
      crop:{x:cropSel.x,y:cropSel.y,w:cropSel.w,h:cropSel.h},
      canvas_w:bc.width, canvas_h:bc.height
    })
  });
  if(res.ok){downloadBlob(await res.blob(), currentFile.name.replace(/(\.[^.]+)$/,'_cropped$1'));toast('Kırpma uygulandı ve indirildi.','ok');}
  else{const e=await res.json();toast('Hata: '+e.error,'err');}
  exitCropMode();
}

// ─── FILTERS (live preview via CSS on baseCanvas) ─────────
function liveFilter(){
  if(!filterCanvas) return;
  const br=document.getElementById('fxBr').value;
  const co=document.getElementById('fxCo').value;
  const sa=document.getElementById('fxSa').value;
  const sh=document.getElementById('fxSh').value;
  const fx=document.getElementById('fxFilter').value;
  let filter=`brightness(${br}) contrast(${co}) saturate(${sa})`;
  if(fx==='grayscale') filter+=' grayscale(1)';
  else if(fx==='sepia') filter+=' sepia(1)';
  else if(fx==='invert') filter+=' invert(1)';
  else if(fx==='blur') filter+=' blur(3px)';
  filterCanvas.style.filter=filter;
}
function resetFilters(){
  ['fxBr','fxCo','fxSa','fxSh'].forEach(id=>{document.getElementById(id).value=1;rv(id+'V','1.00');});
  document.getElementById('fxFilter').value='none';
  if(filterCanvas) filterCanvas.style.filter='none';
}

// ─── AUDIO BACKGROUND PREVIEW ────────────────────────────
let audBgAnim=null;
let bgVideoFile=null;
document.getElementById('bgVideoInput').addEventListener('change',e=>{
  bgVideoFile=e.target.files[0]||null;
  if(bgVideoFile) document.getElementById('bgVideoName').textContent=bgVideoFile.name;
  else document.getElementById('bgVideoName').textContent='';
});
function previewAudBg(){
  const val=document.getElementById('audioVisual').value;
  document.getElementById('bgVideoRow').style.display=val==='bg_video'?'block':'none';
  if(audBgAnim){cancelAnimationFrame(audBgAnim);audBgAnim=null;}
  const canvas=document.getElementById('audBgCanvas');
  const ctx=canvas.getContext('2d');
  const W=canvas.width, H=canvas.height;
  if(val==='black'){ctx.fillStyle='#000';ctx.fillRect(0,0,W,H);return;}
  if(val==='bg_video'){
    ctx.fillStyle='#111';ctx.fillRect(0,0,W,H);
    ctx.fillStyle='#8090b0';ctx.font='11px sans-serif';ctx.textAlign='center';
    ctx.fillText('🎬 Seçilen video burada görünür',W/2,H/2);return;
  }
  let t=0;
  function frame(){
    audBgAnim=requestAnimationFrame(frame);
    t+=0.04;
    ctx.fillStyle='#060810';ctx.fillRect(0,0,W,H);
    if(val==='bars_purple'||val==='bars_cyan'||val==='fire'){
      const n=18, bw=Math.floor((W-20)/n/1.3), gap=2;
      const total=n*(bw+gap); const sx=(W-total)//2;
      for(let i=0;i<n;i++){
        const ph=t*5+i*0.4;
        const h=Math.floor(8+H*0.7*Math.abs(Math.sin(ph)));
        const x0=sx+i*(bw+gap);
        const y0=H/2-h/2;
        if(val==='bars_purple'){
          const br=Math.floor(160+90*Math.abs(Math.sin(ph*0.9)));
          ctx.fillStyle=`rgb(${br},${Math.floor(50+40*Math.abs(Math.sin(ph*1.5)))},${Math.min(255,Math.floor(200+50*Math.abs(Math.sin(ph*1.2))))})`;
        } else if(val==='bars_cyan'){
          ctx.fillStyle=`rgb(${Math.floor(10+20*Math.abs(Math.sin(ph)))},${Math.floor(160+90*Math.abs(Math.sin(ph*0.8)))},${Math.floor(180+70*Math.abs(Math.sin(ph*1.1)))})`;
        } else {
          const ratio=1;
          ctx.fillStyle=`rgb(220,${Math.floor(h/H*160)},${Math.floor(h/H*h/H*40)})`;
        }
        ctx.fillRect(x0,y0,bw,h);
      }
    } else if(val==='wave_green'){
      ctx.strokeStyle='#10b981'; ctx.lineWidth=2; ctx.beginPath();
      for(let x=0;x<W;x++){
        const y=H/2+H*0.3*Math.sin(2*Math.PI*0.015*x+t*4);
        x===0?ctx.moveTo(x,y):ctx.lineTo(x,y);
      }
      ctx.stroke();
      ctx.strokeStyle='rgba(16,185,129,0.4)'; ctx.lineWidth=1; ctx.beginPath();
      for(let x=0;x<W;x++){
        const y=H/2+H*0.2*Math.sin(2*Math.PI*0.02*x+t*3+1);
        x===0?ctx.moveTo(x,y):ctx.lineTo(x,y);
      }
      ctx.stroke();
    } else if(val==='circles'){
      for(let r=0;r<5;r++){
        const ph=t*2+r*0.8;
        const rad=15+r*18+8*Math.sin(t*2+r);
        const br=Math.floor(80+175*Math.abs(Math.sin(ph)));
        ctx.beginPath();
        ctx.arc(W/2,H/2,rad,0,Math.PI*2);
        ctx.strokeStyle=`rgb(${br},${Math.floor(30+60*Math.abs(Math.sin(ph*0.7)))},${Math.min(255,Math.floor(150+100*Math.abs(Math.sin(ph*1.3))))})`;
        ctx.lineWidth=2.5;
        ctx.stroke();
      }
    }
  }
  frame();
}
// Init preview on panel open
setTimeout(()=>previewAudBg(),100);
async function applyFiltersDownload(){
  if(!sessionId) return;
  const res=await fetch('/session/'+sessionId+'/img_apply',{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({
      adjust:{brightness:+document.getElementById('fxBr').value, contrast:+document.getElementById('fxCo').value, saturation:+document.getElementById('fxSa').value, sharpness:+document.getElementById('fxSh').value},
      filter:document.getElementById('fxFilter').value,
      canvas_w:document.getElementById('baseCanvas').width,
      canvas_h:document.getElementById('baseCanvas').height,
      overlays:collectOverlays()
    })
  });
  if(res.ok){downloadBlob(await res.blob(), currentFile.name.replace(/(\.[^.]+)$/,'_edited$1'));toast('Filtreler uygulandı ve indirildi.','ok');}
  else{const e=await res.json();toast('Hata: '+e.error,'err');}
}

// ─── ROTATE / FLIP ────────────────────────────────────────
async function rotateProp(deg){
  if(!sessionId) return;
  const bc=document.getElementById('baseCanvas');
  const res=await fetch('/session/'+sessionId+'/img_apply',{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({rotate:deg, canvas_w:bc.width, canvas_h:bc.height})
  });
  if(res.ok){downloadBlob(await res.blob(), currentFile.name.replace(/(\.[^.]+)$/,'_rotated$1'));toast('Döndürüldü ve indirildi.','ok');}
  else{const e=await res.json();toast('Hata: '+e.error,'err');}
}
async function flipProp(dir){
  if(!sessionId) return;
  const bc=document.getElementById('baseCanvas');
  const res=await fetch('/session/'+sessionId+'/img_apply',{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({flip:dir, canvas_w:bc.width, canvas_h:bc.height})
  });
  if(res.ok){downloadBlob(await res.blob(), currentFile.name.replace(/(\.[^.]+)$/,'_flipped$1'));toast('Çevrildi ve indirildi.','ok');}
  else{const e=await res.json();toast('Hata: '+e.error,'err');}
}

// ─── RESIZE ───────────────────────────────────────────────
function fillResPreset(){const v=document.getElementById('rsPreset').value;if(!v)return;const[w,h]=v.split(',');document.getElementById('rsW').value=w;document.getElementById('rsH').value=h;}
async function applyResizeDownload(){
  if(!sessionId) return;
  const w=document.getElementById('rsW').value, h=document.getElementById('rsH').value;
  if(!w&&!h){toast('Boyut girin.','err');return;}
  const bc=document.getElementById('baseCanvas');
  const res=await fetch('/session/'+sessionId+'/img_apply',{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({resize:{w:+w||null,h:+h||null}, canvas_w:bc.width, canvas_h:bc.height})
  });
  if(res.ok){downloadBlob(await res.blob(), currentFile.name.replace(/(\.[^.]+)$/,'_resized$1'));toast('Boyutlandırıldı.','ok');}
  else{const e=await res.json();toast('Hata: '+e.error,'err');}
}

// ─── PDF APPLY ────────────────────────────────────────────
async function applyAndDownloadPdf(){
  if(!sessionId) return;
  // Save current page overlays first
  saveCurrentPageOverlays();
  // Build pages_data from pageStore
  const pages_data={};
  for(const [pg, pdata] of Object.entries(pageStore)){
    if(pdata.overlays && pdata.overlays.length>0){
      pages_data[pg]=pdata;
    }
  }
  const res=await fetch(`/session/${sessionId}/pdf_apply`,{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({pages_data})
  });
  if(res.ok){downloadBlob(await res.blob(), currentFile.name.replace('.pdf','_edited.pdf'));toast('PDF kaydedildi (tüm sayfalar).','ok');}
  else{const e=await res.json();toast('Hata: '+e.error,'err');}
}

// ─── APPLY WITH OVERLAYS DOWNLOAD ────────────────────────
async function applyWithOverlaysDownload(){
  if(!sessionId) return;
  const bc = document.getElementById('baseCanvas');
  const overlays = collectOverlays();
  if(currentType==='Belge'){
    await applyAndDownloadPdf();
    return;
  }
  const res = await fetch('/session/'+sessionId+'/img_apply',{
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({
      overlays,
      canvas_w: bc.width, canvas_h: bc.height,
      adjust:{
        brightness: +document.getElementById('fxBr').value,
        contrast:   +document.getElementById('fxCo').value,
        saturation: +document.getElementById('fxSa').value,
        sharpness:  +document.getElementById('fxSh').value,
      },
      filter: document.getElementById('fxFilter').value,
    })
  });
  if(res.ok){ downloadBlob(await res.blob(), currentFile.name.replace(/(\.[^.]+)$/,'_edited$1')); toast('İndirildi.','ok'); }
  else{ const e=await res.json(); toast('Hata: '+e.error,'err'); }
}

// ─── COLLECT OVERLAYS ─────────────────────────────────────
function collectOverlays(){
  const els=document.querySelectorAll('#stage .ov-el');
  return Array.from(els).map(el=>{
    const base={x:el.offsetLeft, y:el.offsetTop, w:el.offsetWidth, h:el.offsetHeight, type:el.dataset.type, opacity:parseFloat(el.dataset.opacity||1)};
    if(el.dataset.type==='text'){
      // grab only the text node, ignore child elements (handles)
      const txtNode = Array.from(el.childNodes).find(n=>n.nodeType===3);
      const txt = txtNode ? txtNode.textContent.trim() : (el.dataset.textContent||'');
      return {...base, text:txt, color:el.dataset.color||'#ffffff', fontSize:parseInt(el.style.fontSize||24)};
    } else {
      return {...base, src:el.dataset.src||''};
    }
  });
}

// ─── MAIN CONVERSION ──────────────────────────────────────
function selExt(ext){
  const btn=document.querySelector(`.fmt-btn[data-ext="${ext}"]`);
  if(!btn||btn.classList.contains('off')) return;
  document.querySelectorAll('.fmt-btn').forEach(b=>b.classList.remove('on'));
  btn.classList.add('on'); selectedExt=ext;
  document.getElementById('cfTgt').textContent=ext.replace('.','').toUpperCase();
  document.getElementById('tbConvert').disabled=false;
  document.getElementById('tbConvert').innerHTML=`<i class="fas fa-bolt"></i> DÖNÜŞTÜR → ${ext.replace('.','').toUpperCase()}`;
}

async function startConversion(){
  if(!currentFile||!selectedExt) return;
  const form=new FormData();
  form.append('file',currentFile);
  form.append('target_format',selectedExt);
  form.append('file_type',currentType);
  form.append('trim_start',document.getElementById('trimStart')?.value||'');
  form.append('trim_end',document.getElementById('trimEnd')?.value||'');
  form.append('crop_mode',document.getElementById('cropMode')?.value||'none');
  form.append('video_res',document.getElementById('videoRes')?.value||'original');
  const avVal=document.getElementById('audioVisual')?.value||'bars_purple';
  form.append('audio_visual', avVal==='bg_video' ? 'bg_video' : avVal);
  const bgVidFile=document.getElementById('bgVideoInput')?.files[0];
  if(avVal==='bg_video' && bgVidFile) form.append('bg_video', bgVidFile);
  form.append('audio_bitrate',document.getElementById('audioBitrate')?.value||'');
  form.append('audio_channels',document.getElementById('audioChannels')?.value||'');

  document.getElementById('tbConvert').disabled=true;
  document.getElementById('tbSave').disabled=true;
  document.getElementById('tbSave2').disabled=true;
  document.getElementById('progBar').style.display='block';
  setProg(0,'run','Dosya yükleniyor...');

  try{
    const res=await fetch('/upload_and_convert',{method:'POST',body:form});
    const data=await res.json();
    if(data.error){setProg(0,'err',data.error);toast(data.error,'err');document.getElementById('tbConvert').disabled=false;return;}
    pollProgress(data.task_id);
  }catch(e){setProg(0,'err','Sunucu hatası.');document.getElementById('tbConvert').disabled=false;}
}

function pollProgress(tid){
  const iv=setInterval(async()=>{
    try{
      const data=await(await fetch('/progress/'+tid)).json();
      const pct=Math.min(100,Math.round((data.progress||0)*100));
      if(data.status==='error'){clearInterval(iv);setProg(pct,'err','Hata: '+(data.message||''));toast(data.message,'err');document.getElementById('tbConvert').disabled=false;}
      else if(data.status==='completed'){
        clearInterval(iv); setProg(100,'ok','Tamamlandı!');
        document.getElementById('pbLbl').textContent='Tamamlandı ✓';
        finalTaskId=tid;
        document.getElementById('tbSave').disabled=false;
        document.getElementById('tbSave2').disabled=false;
        document.getElementById('tbConvert').disabled=false;
        toast('Tamamlandı! "Farklı Kaydet" ile indirebilirsiniz.','ok');
      } else {
        setProg(pct,'run',data.status==='converting'?'Dönüştürülüyor...':'İşleniyor...');
      }
    }catch(e){}
  },800);
}
function setProg(pct,type,msg){
  document.getElementById('pbFill').style.width=pct+'%';
  document.getElementById('pbPct').textContent=pct+'%';
  document.getElementById('pbMsg').textContent=msg;
  document.getElementById('sdot').className='sdot '+type;
}
async function saveResult(){
  // If there are overlays on stage, bake them in first
  const overlays = collectOverlays();
  if(sessionId && overlays.length > 0){
    if(currentType === 'Görüntü'){
      // bake overlays into image and download
      const bc = document.getElementById('baseCanvas');
      const res = await fetch('/session/'+sessionId+'/img_apply',{
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({
          overlays,
          canvas_w: bc.width, canvas_h: bc.height,
          adjust:{
            brightness: +document.getElementById('fxBr').value,
            contrast:   +document.getElementById('fxCo').value,
            saturation: +document.getElementById('fxSa').value,
            sharpness:  +document.getElementById('fxSh').value,
          },
          filter: document.getElementById('fxFilter').value,
        })
      });
      if(res.ok){ downloadBlob(await res.blob(), currentFile.name.replace(/(\.[^.]+)$/,'_final$1')); return; }
      else{ const e=await res.json(); toast('Kaydetme hatası: '+e.error,'err'); return; }
    } else if(currentType === 'Belge'){
      // bake overlays into PDF
      await applyAndDownloadPdf();
      return;
    }
  }
  // No overlays or video/audio — use conversion result
  if(finalTaskId) window.location.href='/download/'+finalTaskId;
  else toast('Önce bir dönüşüm yapın veya overlay ekleyin.','err');
}

function resetAll(){
  if(videoEl){videoEl.pause();videoEl=null;}
  if(audioEl){audioEl.pause();audioEl=null;}
  currentFile=null; currentType=''; selectedExt=''; finalTaskId=''; sessionId='';
  Object.keys(pageStore).forEach(k=>delete pageStore[k]);
  canvasW=0; canvasH=0;
  document.getElementById('dropzone').style.display='flex';
  document.getElementById('editorWrap').style.display='none';
  document.querySelectorAll('.fmt-btn').forEach(b=>{b.classList.remove('on');b.classList.add('off');});
  document.querySelectorAll('.tb-ctx').forEach(el=>el.classList.remove('show'));
  document.getElementById('tbConvert').disabled=true;
  document.getElementById('tbSave').disabled=true;
  document.getElementById('tbSave2').disabled=true;
  document.getElementById('tbConvert').innerHTML='<i class="fas fa-bolt"></i> DÖNÜŞTÜR';
  document.getElementById('hiddenFile').value='';
  clearAllOverlays(); exitCropMode();
  if(filterCanvas) filterCanvas.style.filter='none';
  resetFilters();
}

// ─── PROPS PANEL SWITCHING ────────────────────────────────
function showProps(id){
  ['propFilters','propTrim','propVidopts','propAudfx','propAudbg'].forEach(pid=>{
    const el=document.getElementById(pid);
    if(el) el.style.display='none';
  });
  const target=document.getElementById('prop'+id.charAt(0).toUpperCase()+id.slice(1));
  if(target) target.style.display='block';
}

// ─── UTILS ───────────────────────────────────────────────
function rv(id,val){const el=document.getElementById(id);if(el) el.textContent=parseFloat(val).toFixed(2);}
function fmtT(s){if(!s||isNaN(s))return'0:00';return Math.floor(s/60)+':'+(Math.floor(s%60)+'').padStart(2,'0');}
async function downloadBlob(blob,name){const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;a.download=name;document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(url);}
function toast(msg,type='ok'){const el=document.createElement('div');el.className='toast '+type;el.innerHTML=`<i class="fas ${type==='ok'?'fa-circle-check':'fa-circle-exclamation'}" style="color:${type==='ok'?'var(--g)':'var(--r)'}"></i> ${msg}`;document.body.appendChild(el);setTimeout(()=>el.remove(),4200);}
document.addEventListener('keydown',e=>{
  if((e.ctrlKey||e.metaKey)&&e.key==='o'){e.preventDefault();document.getElementById('hiddenFile').click();}
  if((e.ctrlKey||e.metaKey)&&e.key==='s'){e.preventDefault();saveResult();}
  if(e.key==='Delete'&&selectedEl) deleteSelected();
  if(e.key==='Escape') exitCropMode();
});
</script>
</body>
</html>
"""

if __name__=='__main__':
    print('\n✦ gecelerieditor  →  http://127.0.0.1:5000\n')
    threading.Timer(1.2, lambda: webbrowser.open('http://127.0.0.1:5000')).start()
    app.run(host='127.0.0.1', port=5000, debug=False)