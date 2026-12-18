"""Kiểm thử đầu-cuối phần lõi (giả lập bước cần mạng). Chạy: python tests/test_app.py
Cần: ffmpeg, và pip install httpx (cho TestClient)."""
import os, sys, time, subprocess, json, shutil, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
tmp = tempfile.mkdtemp(); os.environ['VDT_DATA'] = tmp
SAMPLE = os.path.join(tmp, 'in.mp4')
subprocess.run(['ffmpeg','-y','-v','error','-f','lavfi','-i','testsrc=size=640x360:rate=25:duration=12','-f','lavfi','-i','sine=frequency=300:duration=12','-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac','-shortest',SAMPLE],check=True)
os.environ.pop('ANTHROPIC_API_KEY', None)
sys.path.insert(0, ROOT)
from fastapi.testclient import TestClient
from app import pipeline as P, jobs, settings, paths
import app.main as M

P.transcribe = lambda path: ([{'start':0.5,'end':3.0,'text':'你好世界'},{'start':3.5,'end':5.0,'text':'这是一个很长很长的测试句子用来检查加速'},{'start':7.0,'end':10.5,'text':'再见'}], 'zh')
P.translate = lambda segs, lang, log: [{**s,'text':f'[{lang}] câu {i+1} thử nghiệm'} for i,s in enumerate(segs)]
def fake_synth(text, voice, out, tries=3):
    subprocess.run(['ffmpeg','-y','-v','error','-f','lavfi','-i',f'sine=frequency=600:duration={0.06*len(text)}','-f','wav',str(out)],check=True)
P.synth = fake_synth
opened = []
M.open_path = lambda p, reveal=False: opened.append((str(p), reveal))

outdir = os.path.join(tmp, 'Videos')
FAILS = []
def ok(c, m):
    print(('PASS ' if c else 'FAIL ') + m)
    if not c: FAILS.append(m)

with TestClient(M.app) as c:
    ok(c.get('/').status_code == 200 and 'Cài đặt' in c.get('/').text, 'giao diện có nút Cài đặt')
    ok(c.get('/api/config').json()['ai_key'] is False, 'chưa có khóa -> ai_key false')
    r = c.post('/api/jobs', json={'urls':['https://a.b/c'],'options':{'langs':['vi']}})
    ok(r.status_code == 400 and 'Cài đặt' in r.json()['detail'], 'thiếu khóa -> báo mở Cài đặt')
    # lưu cài đặt
    ok(c.post('/api/settings', json={'api_key':'sk-ant-test-1234567890abcd','whisper_model':'base','claude_model':'claude-sonnet-5-5','output_dir':outdir}).json()['ok'], 'lưu cài đặt')
    s = c.get('/api/settings').json()
    ok(s['has_key'] and s['key_hint']=='…abcd' and 'sk-ant' not in json.dumps(s), 'API không lộ khóa, chỉ gợi ý 4 ký tự cuối')
    ok(os.environ['WHISPER_MODEL']=='base' and os.environ['ANTHROPIC_API_KEY'].endswith('abcd'), 'cài đặt áp dụng vào môi trường')
    ok(json.load(open(paths.DATA_DIR/'config.json'))['output_dir']==outdir, 'ghi config.json')
    c.post('/api/settings', json={'whisper_model':'small','claude_model':'claude-sonnet-5-5','output_dir':outdir})  # không gửi api_key -> giữ nguyên
    ok(c.get('/api/settings').json()['has_key'], 'bỏ trống khóa thì giữ khóa cũ')
    ok(c.post('/api/settings', json={'whisper_model':'huge','claude_model':'x'*5,'output_dir':''}).status_code==422, 'mô hình whisper không hợp lệ bị từ chối')
    ok(c.post('/api/settings', json={'whisper_model':'small','claude_model':'claude-sonnet-5-5','output_dir':'/proc/x/y'}).status_code==400, 'thư mục không ghi được bị từ chối')
    # chạy job với Romania
    opts = {'langs':['vi','ro'],'dub':True,'subs':True,'gender':'female','bg_volume':0.1}
    r = c.post('/api/upload', files=[('files',('Phim: demo?.mp4',open(SAMPLE,'rb'),'video/mp4'))], data={'options':json.dumps(opts)})
    jid = r.json()['ids'][0]
    for _ in range(120):
        j = next(x for x in c.get('/api/jobs').json() if x['id']==jid)
        if j['status'] in ('done','error'): break
        time.sleep(1)
    ok(j['status']=='done', f"job hoàn thành ({j['status']} {j['error']})")
    ok(j['title']=='Phim: demo?', f"tiêu đề lấy từ tên file không đuôi: {j['title']!r}")
    files = sorted(os.listdir(outdir)); print('   thư mục xuất:', files)
    ok(files==['Phim demo - ro.mp4','Phim demo - vi.mp4'], 'tên file xuất đã làm sạch ký tự cấm')
    ok(not any(f.startswith('dub_') for f in os.listdir(paths.JOBS_DIR/jid)), 'đã dọn file âm thanh tạm')
    o = j['outputs'][1]
    ok(o['lang']=='ro' and os.path.isfile(o['path']), 'có kết quả tiếng Romania')
    # mở file
    ok(c.post('/api/open', json={'job_id':jid,'name':o['name']}).status_code==200 and opened[-1][0]==o['path'], 'mở video')
    c.post('/api/open', json={'job_id':jid,'name':o['name'],'reveal':True}); ok(opened[-1][1] is True, 'hiện trong thư mục')
    ok(c.post('/api/open', json={'job_id':jid,'name':'../../etc/passwd'}).status_code==404, 'tên file lạ bị chặn')
    c.post('/api/open', json={'target':'output'}); ok(opened[-1][0]==outdir, 'mở thư mục video')
    # xóa job: file đã xuất vẫn còn
    c.delete(f'/api/jobs/{jid}')
    ok(not (paths.JOBS_DIR/jid).exists() and len(os.listdir(outdir))==2, 'xóa job giữ lại file đã xuất')

# desktop: máy chủ khởi động trong luồng riêng và phục vụ giao diện
import desktop, urllib.request
server, port = desktop.start_server()
html = urllib.request.urlopen(f'http://127.0.0.1:{port}/').read().decode()
ok('Video Dub Tool' in html, f'desktop.start_server phục vụ giao diện ở cổng {port}')
server.should_exit = True

print(f"\n{'TẤT CẢ ĐẠT' if not FAILS else str(len(FAILS)) + ' MỤC THẤT BẠI'}")
sys.exit(1 if FAILS else 0)
