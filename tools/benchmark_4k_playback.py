"""The production FrameReviewer window in Maya 2024's offscreen Qt runtime."""
import argparse
import json
import os
import statistics
import tempfile
import sys
import time
from pathlib import Path

p=argparse.ArgumentParser()
p.add_argument('package_parent')
p.add_argument('media')
p.add_argument('--width',type=int,default=2048)
p.add_argument('--forward',type=float,default=10)
p.add_argument('--reverse',type=float,default=10)
p.add_argument('--soak',type=float,default=0)
p.add_argument('--prefix',default='')
p.add_argument('--include-lanes',action='store_true',help='Keep timeline thumbnails and waveform enabled.')
p.add_argument('--early-drag-ms', type=float,
               help='Measure a far-away first drag this many ms after first picture.')
p.add_argument('--early-hold-ms', type=float, default=0,
               help='Hold the first pointer press after preview before releasing it.')
p.add_argument('--early-drag-only', action='store_true',
               help='Exit after --early-drag-ms to make repeated cold measurements cheaper.')
p.add_argument('--startup-play',action='store_true',help='Measure immediate play while the optional timeline lanes open.')
args=p.parse_args()
if args.early_drag_only and (args.early_drag_ms is None or args.startup_play):
    p.error('--early-drag-only requires --early-drag-ms and no --startup-play')
# A benchmark must never import or write production scene preferences.
scratch=tempfile.TemporaryDirectory(prefix='framereviewer-stress-')
for leaf in ('maya','settings'):
    Path(scratch.name,leaf).mkdir()
os.environ.update(QT_QPA_PLATFORM='offscreen', MAYA_APP_DIR=str(Path(scratch.name,'maya')),
                  FRAMEREVIEWER_TEST_SETTINGS_DIR=str(Path(scratch.name,'settings')),
                  MAYA_DISABLE_CIP='1', MAYA_DISABLE_CER='1')
sys.path.insert(0,args.package_parent)
from PySide2 import QtCore, QtGui, QtWidgets
QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_ShareOpenGLContexts)
app=QtWidgets.QApplication([])
from maya import standalone
standalone.initialize(name='python')
from framereviewer.app.window import FrameReviewerWindow
from framereviewer.playback import player as player_module

# mayapy has the real Maya scene engine but no dock to attach to.
FrameReviewerWindow.setVisible = QtWidgets.QDialog.setVisible
w=FrameReviewerWindow()
w.cache_policy.decode_width=args.width
w.act_thumbs.setChecked(args.include_lanes)
w.act_wave.setChecked(args.include_lanes)
w._set_muted(True)
QtWidgets.QDialog.show(w)
app.processEvents()
player=w.player
presented=[]
transport=[]
painted=[]
samples=[]
display_kind=None

def clock():
    return time.perf_counter()

def received(frame):
    global display_kind
    display_kind=('exact',frame)
    presented.append((frame,clock()))
    transport.append(('exact',frame,clock()))

def reverse_preview(frame):
    global display_kind
    display_kind=('reverse-preview',frame)
    transport.append(('reverse-preview',frame,clock()))

def sample(pixmap,frame):
    global display_kind
    display_kind=('preview',frame)
    samples.append((frame,clock()))
    sample_original(pixmap,frame)

class PaintProbe(QtCore.QObject):
    def eventFilter(self,obj,event):
        if event.type()==QtCore.QEvent.Paint and display_kind is not None:
            painted.append((display_kind[0],display_kind[1],clock()))
        return False

sample_original=w.surface.set_scrub_preview
w.surface.set_scrub_preview=sample
player.framePresented.connect(received)
if hasattr(player, "playbackPreviewPresented"):
    player.playbackPreviewPresented.connect(reverse_preview)
paint_probe=PaintProbe()
w.surface.viewport().installEventFilter(paint_probe)

def spin(condition=lambda:False,seconds=4):
    until=clock()+seconds
    while not condition() and clock()<until:
        app.processEvents()
        time.sleep(.0008)
    return condition()

def out(label,data):
    print(args.prefix,label,json.dumps(data),flush=True)

def median(xs):
    return round(statistics.median(xs),2) if xs else None

def p95(xs):
    return round(sorted(xs)[min(len(xs)-1,int(.95*len(xs)))],2) if xs else None

def open_media():
    global display_kind
    display_kind=None
    presented.clear()
    painted.clear()
    t=clock()
    w._load_path(args.media,remember_recent=True)
    assert spin(lambda: len(presented)>0,seconds=10), w.status_lbl.text()
    out('open',{'first_picture_ms':round((presented[0][1]-t)*1000,1),
                'fps':player.fps,'frames':player.frame_count,'decoded':list(player.cache.size)})

def measure_play(seconds,start,direction,label):
    global display_kind
    player.pause()
    player.set_speed(direction)
    player.seek(start)
    assert spin(lambda: player._presented==start,seconds=8), (start,w.status_lbl.text())
    presented.clear()
    painted.clear()
    display_kind=None
    transport.clear()
    player.play()
    assert spin(lambda:bool(transport),seconds=5), (label,w.status_lbl.text())
    t=transport[0][2]
    memory=[]
    until=t+seconds
    while clock()<until and player.playing:
        app.processEvents()
        memory.append(len(player.cache._frames))
        time.sleep(.0008)
    pos=player.current_frame
    player.pause()
    got=[(f,s) for kind,f,s in transport if t<=s<until]
    preview_count=sum(kind=='reverse-preview' and t<=s<until for kind,f,s in transport)
    distinct_painted=[]
    for kind,f,s in painted:
        if kind in ('exact','reverse-preview') and s<until and (not distinct_painted or distinct_painted[-1][0]!=f):
            distinct_painted.append((f,s))
    delay=[1000*(b[1]-a[1]) for a,b in zip(got,got[1:])]
    lost=0
    wraps=0
    for a,b in zip(got,got[1:]):
        if (b[0]-a[0])*direction<0: wraps+=1
        elapsed=((b[0]-a[0])*direction)%player.frame_count
        lost+=max(0,elapsed-1)
    t_pause=clock()
    assert spin(lambda:player._presented==pos,seconds=5),(pos,w.status_lbl.text())
    out(label,{'wall_seconds':seconds,'preview_frames':preview_count,'pause_to_original_ms':round(1000*(clock()-t_pause),1),'presented':len(got),'painted':len(distinct_painted),
               'view_fps':round(len(distinct_painted)/seconds,2),'missing_between':lost,
               'median_gap_ms':median(delay),'p95_gap_ms':p95(delay),
               'worst_gap_ms':round(max(delay),2) if delay else None,'wraps':wraps,
               'range':player.cached_ranges(),'resident_max':max(memory,default=0),'frame':pos})

def click(kind,frame):
    track=w.timeline
    x=track._x_for(frame)
    y=track.height()-8
    pt=QtCore.QPointF(QtCore.QPointF(x,y).toPoint())
    mb=QtCore.Qt.LeftButton
    none=QtCore.Qt.NoButton
    e=QtGui.QMouseEvent(kind,pt,none if kind==QtCore.QEvent.MouseMove else mb,
                       none if kind==QtCore.QEvent.MouseButtonRelease else mb,
                       QtCore.Qt.NoModifier)
    t=clock()
    app.sendEvent(track,e)
    return (t,track._frame_for(pt.x()))

def measure_jumps(label,targets):
    times=[];exact=[];immediate=[];out_range=0
    for f in targets:
        present0=len(presented);paint0=len(painted)
        out_range+=not player.cache.has(f)
        t,actual=click(QtCore.QEvent.MouseButtonPress,f)
        _,last=click(QtCore.QEvent.MouseButtonRelease,f)
        assert last==actual
        if not spin(lambda:player._presented==actual,seconds=5):
            c=player.cache; d=c._decoder
            out('seek-timeout',{'target':actual,'current':player.current_frame,'presented':player._presented,
                'active':c._active,'head':c._playhead,'failed':c._failed_frame,
                'generation':c._generation, 'wanted':c.wanted()[:12],'resident':c.cached_ranges(),
                'staged':[(g,f) for g,f,_ in c._pending],
                'decode':None if d is None else [d.start_frame,d.position,d.ceiling,d.end,d.stopped,
                                                None if d._proc is None else d._proc.poll()]})
            raise RuntimeError('exact seek timed out')
        spin(seconds=.011)
        draws=[q[2] for q in painted[paint0:] if q[1]==actual and q[2]>=t]
        rendered=[q[1] for q in presented[present0:] if q[0]==actual]
        times.append(round(1000*(min(draws)-t),2) if draws else None)
        exact.append(round(1000*(min(rendered)-t),2) if rendered else None)
        immediate.append(any(q[0]=='preview' and q[1]==actual for q in painted[paint0:]))
    out(label,{'count':len(targets),'outside_ram':out_range,'visual_ms':times,'exact_ms':exact,
               'p95_visual_ms':p95([x for x in times if x is not None]),
               'p95_exact_ms':p95([x for x in exact if x is not None]),
               'previewed':sum(immediate)})

def drag(label,targets):
    wanted={}
    motion=[]
    stage0=len(samples)
    p0=len(presented)
    painted.clear()
    for i,f in enumerate(targets):
        t,actual=click(QtCore.QEvent.MouseButtonPress if i==0 else QtCore.QEvent.MouseMove,f)
        wanted[actual]=t
        if i<len(targets)-1:
            spin(seconds=.009)
    final,actual=click(QtCore.QEvent.MouseButtonRelease,targets[-1])
    ok=spin(lambda:player._presented==actual,seconds=5)
    assert ok
    ptiles={}
    for kind,f,s in painted:
        request=wanted.get(f)
        if request is not None and request<=s and f not in ptiles:
            ptiles[f]=(s-request)*1000
    exact=[(t-final)*1000 for f,t in presented[p0:] if f==actual and t>=final]
    out(label,{'requests':len(wanted),'shown':len(ptiles),'p95_ms':p95(list(ptiles.values())),
               'preview_events':len(samples)-stage0,'release_to_exact_ms':min(exact) if exact else 0})

def first_drag(wait_ms):
    spin(seconds=max(0, wait_ms) / 1000)
    initial = player._scrub_index.status()[0]
    target = player.frame_count - 69
    first = len(painted)
    t, actual = click(QtCore.QEvent.MouseButtonPress, target)

    def feedback():
        return next(((kind, frame, when) for kind, frame, when in painted[first:]
                     if when >= t and (kind == 'preview' or frame == actual)), None)

    assert spin(feedback, seconds=4), 'The first drag never painted a picture.'
    kind, frame, when = feedback()
    spin(seconds=max(0, args.early_hold_ms) / 1000)
    release, actual = click(QtCore.QEvent.MouseButtonRelease, target)
    assert spin(lambda: player._presented == actual, seconds=5)
    exact_time = next(when for frame, when in reversed(presented) if frame == actual)
    out('early-first-drag', {'samples_ready': initial, 'shown_frame': frame, 'target': actual,
                            'kind': kind, 'feedback_ms': round((when - t) * 1000, 2),
                            'hold_ms': args.early_hold_ms,
                            'press_to_exact_ms': round((exact_time - t) * 1000, 2),
                            'release_to_exact_ms': round(max(0, exact_time - release) * 1000, 2)})


try:
    open_media()
    assert player.frame_count >= 1440 and player.fps >= 59, 'Use the 24-second 4K/60 motion test file.'
    if args.startup_play:
        measure_play(args.forward,0,1,'startup-play')
    if args.early_drag_ms is not None and not args.startup_play:
        first_drag(args.early_drag_ms)
    if not args.early_drag_only:
        initial=player._scrub_index.status()
        measure_jumps('cold', [1000,185,1180,340,890,550])
        player.pause()
        wait=clock()
        assert spin(lambda: player._scrub_index.status()[1],seconds=38), player._scrub_index.status()
        out('index',{'initial':initial,'ready':player._scrub_index.status(),'remaining_s':round(clock()-wait,2)})
        measure_jumps('indexed-outside-cache',[1250,220,1050,410,950,630,1400,310])
        drag('drag-fast-forward',range(180,1260,18))
        drag('drag-fast-reverse',range(1280,190,-18))
        measure_play(args.forward,170,1,'forward')
        measure_play(args.reverse,1200,-1,'reverse')
        if args.soak:
            measure_play(args.soak,170,1,'forward-soak')
            measure_play(args.soak,1200,-1,'reverse-soak')
    w.close()
    app.processEvents()
    scratch.cleanup()
except BaseException:
    import traceback
    traceback.print_exc()
    scratch.cleanup()
    os._exit(1)
os._exit(0)
