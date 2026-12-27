"""Optional Access1 module: identity catalogue and submission, no access policy."""
import hashlib
import re
import ipaddress
import itertools
import json
import logging
import math
import os
import queue
import secrets
import socket
import ssl
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4
from . import ENTRY8_DOOR, edition, restore, access1_receipts
from .access1_journal import FILE_NAME as JOURNAL_FILE, RequestJournal
from .access1_sightings import door_event_id
from .access1_transport import DoorListError, POOL_VERSION, Transport
from .recognition_capture import emit as capture_emit

log=logging.getLogger('faceid.access1')
# Result checks after a pending POST: reporting only, the door path does not wait on them.
RESULT_POLL_SECONDS=(.1,.2,.3)
# Offsets from the single POST for the private per-grant connector. Reserve
# late checks too, so a slow controller does not exhaust fast polls at 1.5s.
ENTRY8_RESULT_OFFSETS=(.16,.37,.68,.97,1.08,1.15,1.20,1.25,1.30,1.35,1.40,1.45,1.50,1.59,1.69,1.79,1.90,2.02)
# 7.6.13: Access1 tells FaceID when a camera's door changes; this check is the backup.
SYNC_SECONDS=6*3600
POLL_SECONDS=10             # an Access1 that does not send changes is asked as before
SYNC_RETRY_SECONDS=(2,5,15,30,60)
SYNC_GAP_SECONDS=3          # between two rounds at least; Access1 takes 30 a minute
# Access1's answers that mean FaceID's picture of it is out of date.
OUTDATED_REASONS={'faceid_camera_unmapped','faceid_camera_reassigned','faceid_disabled'}


def atomic(path,value):
    temporary=path.with_name(path.name+'.'+uuid4().hex+'.tmp')
    try:
        with temporary.open('x',encoding='utf-8') as handle:
            os.chmod(temporary,0o600);json.dump(value,handle,ensure_ascii=False)
            handle.flush();os.fsync(handle.fileno())
        os.replace(temporary,path)
    finally:temporary.unlink(missing_ok=True)


def recognition_payload(instance_id,request_id,person_id,camera_id,evidence_ts,expires_at,event,binding):
    """Build wire data only. Authorization and transport stay in the connector."""
    stamp=lambda value:datetime.fromtimestamp(value,timezone.utc).isoformat()
    payload={'schema_version':'1.0','instance_id':instance_id,'event_id':request_id,
        'person_id':person_id,'camera_id':camera_id,'recognized_at':stamp(evidence_ts),'expires_at':stamp(expires_at),
        'recognition':{'score':event.get('score'),'metric':'face_embedding_similarity'},
        'liveness':{'status':'passed','method':'rgb_passive','score':event.get('liveness_score'),
                    'confirmed_frames':event.get('liveness_frames',0)}}
    payload['camera_binding']=binding
    return payload


class Access1Integration:
    def __init__(self,data_dir,audit,*,gallery=None,processor=None,options=None):
        self.path=Path(data_dir)/'access1.json'
        self.security_path=Path(data_dir)/'access1-security.json'
        self.ha_receipts=access1_receipts.configured()
        self.secure=True
        self.last_submission=None
        self._result_queue=queue.Queue(maxsize=50)
        self._security_changed=threading.Event()
        self._connection_check_lock=threading.Lock()
        self._connection_check_cache=None
        try:
            security=json.loads(self.security_path.read_text(encoding='utf-8'))
            # Only a complete, explicitly acknowledged saved decision may relax trust.
            self.secure=not (isinstance(security,dict) and security.get('secure') is False
                            and security.get('risk_acknowledged') is True
                            and isinstance(security.get('approved_by'),str) and bool(security['approved_by']))
        except (OSError,ValueError):pass
        self.audit,self.gallery,self.processor=audit,gallery,processor
        self.options=options or {};self.transport=None;self.server=None
        connector=Path(data_dir)/'access1-connector.json'
        if connector.is_file():
            # Wizard-managed configuration is authoritative after pairing.
            self.options=json.loads(connector.read_text(encoding='utf-8'))
        self._lock=threading.RLock();self._queue=queue.Queue(maxsize=50);self.state='disabled'
        saved=json.loads(self.path.read_text(encoding='utf-8')) if self.path.is_file() else {}
        self.config={'instance_id':str(UUID(saved['instance_id'])) if saved.get('instance_id') else str(uuid4()),
                     'cameras':saved.get('cameras',{}) if saved.get('instance_id') else {}}
        if saved.get('instance_id') and isinstance(saved.get('direct_cameras'),list):
            self.config['direct_cameras']=saved['direct_cameras']
        # 7.6.16: the pool of door cameras last sent to Access1, {'pairing','revision','grants'}.
        # The camera profiles are the only place where a camera becomes one; this is the sent copy.
        if saved.get('instance_id') and self._valid_pool(saved.get('door_pool')):
            self.config['door_pool']=saved['door_pool']
        # 7.6.18: Access1 holds a newer list than this FaceID: {'pairing','revision','approved'}. Only the
        # administrator's next switch ("approved") may replace it, also after a restart.
        conflict=saved.get('door_conflict')
        if (saved.get('instance_id') and isinstance(conflict,dict) and isinstance(conflict.get('pairing'),str)
                and type(conflict.get('revision')) is int):
            self.config['door_conflict']={**conflict,'approved':conflict.get('approved') is True}
        # The cameras that opened doors before 7.6.16, shown until somebody decided about each.
        before=saved.get('door_before',saved.get('door_cameras'))
        if saved.get('instance_id') and isinstance(before,list) and all(isinstance(item,str) for item in before):
            self.config['door_before']=before
        self.data_dir=Path(data_dir).resolve()
        self._conflict_unsaved=False    # 7.6.20: a refusal the disk did not take yet; saved with the next one
        self._grants={};self.grants_readable=True   # camera name -> activation ID, from the profiles
        self._acknowledged={}       # Access1 camera ID -> activation ID Access1 has confirmed
        self._doors=None            # Access1 camera ID -> activation ID it was assigned under
        self.sync_block=None        # why Access1's last answer lets no request leave
        # 7.6.17: new every time the right to ask returns. Part of `assignment`, so that pictures
        # and requests from before such a break never count after it.
        self._breaks=itertools.count(1);self._authority=0
        self.damaged_profile=None
        # 7.6.13: requests wait for Access1's own answer after every start.
        self.doors_verified=False
        self._bindings={}           # Access1 camera ID -> identifier of its present assignment
        self._rejected=None         # the connection whose credential Access1 refused (HTTP 401)
        self._claims_restored=False
        self._waiting={}            # event -> (camera, person) recognized while requests waited
        self.sync_mode=None;self.synced_at=None;self.sync_failures=0;self.requests_enabled=None
        if saved.get('request_journal') is True:self.config['request_journal']=True
        self.grants_changed()
        atomic(self.path,self.config)
        # 7.6.11: requests have their own database; a busy history never stops one.
        self.journal=RequestJournal(Path(data_dir)/JOURNAL_FILE,expected=saved.get('request_journal') is True)
        # 7.6.12: requests wait (fail closed) until the journal is ready and the door claims are
        # back; both are retried on their own thread, never on the request path.
        self.claims_ready=True
        self._recovery_started=False
        if audit is not None:audit.request_journal=self.journal
        self._journal_ready()
        if not self.config.get('request_journal'):
            self.config['request_journal']=True     # from now on a missing journal is a lost one
            atomic(self.path,self.config)
        retention=getattr(audit,'retention_days',0)
        if retention and retention>0:self.journal.prune(time.time()-retention*86400)

    def _journal_ready(self):
        """7.6.10's rows are copied before the first request; until then nothing is sent.
        7.6.12: tried once here; a failure is retried by the recovery thread, not by requests."""
        if self.journal.ready:return True
        try:self.journal.migrate(getattr(self.audit,'path',None),resolve=self._request_owner())
        except Exception:
            log.warning('Access1 request journal not ready; door requests wait until it is')
            self._start_recovery()
            return False
        resume=getattr(self.audit,'resume_deletions',None)
        if callable(resume):
            try:resume()
            except Exception:log.warning('Deleted history: the request journal part waits for the next start')
        return True

    def _request_owner(self):
        """Names the (camera, person) of a 7.6.10 request, which stored only Access1's IDs."""
        cameras={camera_id:name for name,camera_id in self.config['cameras'].items()}
        people=None
        def owner(payload):
            nonlocal people
            if people is None:
                people={}
                for slug in (self.gallery.persons() if self.gallery is not None else ()):
                    try:people[self.person_id(slug,create=False)]=slug
                    except (OSError,ValueError):pass
                people.pop(None,None)
            camera,slug=cameras.get(payload.get('camera_id')),people.get(payload.get('person_id'))
            return (camera,slug) if camera and slug else None
        return owner

    def _start_recovery(self):
        with self._lock:
            if self._recovery_started:return
            self._recovery_started=True
        threading.Thread(target=self._recover,daemon=True,name='access1-journal-recovery').start()

    def _recover(self):
        while True:
            time.sleep(5)
            if self._journal_ready() and (self.claims_ready or self.restore_claims()):
                with self._lock:self._recovery_started=False
                log.info('Access1 request journal and door claims ready; door requests resume')
                self._resume_waiting()
                return

    def requests_ready(self):
        """Requests may leave: the journal is ready and the door claims are restored."""
        return self.journal.ready and self.claims_ready

    def not_ready(self):
        """7.6.13: why no request may be made now, or None. Asked before a door claim is taken,
        when a request is queued and right before it is sent. Memory only."""
        if restore.waiting(self.data_dir):return 'restart_required'
        if not self.requests_ready():return 'request_journal_unavailable'
        if self._rejected is not None and self._rejected is self.transport:return 'access1_credentials_invalid'
        if not self.grants_readable:return 'camera_settings_unreadable'
        if self.sync_block is not None:return self.sync_block
        if not self.doors_verified:return 'door_list_unconfirmed'
        if self.requests_enabled is False:return 'access1_requests_disabled'
        return None

    def ask_when_ready(self,camera,slug,event_id):
        """Somebody was recognized at a door while requests had to wait. No claim is taken and no
        request kept: once they may leave again, whoever still stands there is checked anew."""
        reason=self.not_ready() if camera in self._grants and self.transport is not None else None
        if reason is None:return None
        with self._lock:
            self._waiting[event_id]=(camera,slug)
            while len(self._waiting)>64:self._waiting.pop(next(iter(self._waiting)))
            self.last_submission={'state':'blocked','reason':reason,'ts':time.time(),'face_event_id':event_id}
        self._capture({'event_id':event_id,'camera':camera},'access1_queue',state='blocked',reason=reason)
        log.warning('Access1 request of event %s not made: %s',event_id,reason)
        self.sync_now()
        if self.not_ready() is None:self._resume_waiting()     # it became ready meanwhile
        return reason

    def _resume_waiting(self):
        if self.not_ready() is not None:return
        with self._lock:waiting,self._waiting=self._waiting,{}
        native=getattr(getattr(self.processor,'stream_observations',None),'native',None)
        for event_id,(camera,slug) in waiting.items():
            if camera not in self.door_names:continue       # no reader: nothing to ask for
            try:native.retry(camera,slug,event_id)
            except Exception:log.warning('A visitor who waits could not be checked again',exc_info=True)

    def start(self):
        if self.options.get('enabled') is not True:return
        try:
            self.start_directory()
            if self.options.get('access1_url') and self.options.get('access1_token'):
                self.connect(Transport(self.options['access1_url'],self.options['access1_token'],self.options.get('access1_ca'),paired=self.options.get('paired') is True))
                self.activate();self.state='ready'
            else:self.state='directory_only'
        except Exception:
            self.transport=None;self.state='configuration_required'
            log.error('Access1 connector unavailable; verify internal interface, HTTPS certificates and credentials')

    def connect(self,transport):
        """7.6.13: a new connection, at start-up or after pairing. Requests wait until `activate`
        has restored the door claims and this Access1 has sent its own door list."""
        with self._lock:
            self.doors_verified=False;self._bindings={};self._rejected=None
            self._doors=None;self._acknowledged={}
            self.claims_ready=self._claims_restored
            self.sync_mode=None;self.synced_at=None;self.sync_failures=0;self.requests_enabled=None
            self.transport=transport
            self.sync_block='door_pool_outdated' if self._conflict() else None
        self.grants_changed()

    def activate(self):
        """The one way into service, for start-up and pairing. Safe to repeat."""
        if not self.claims_ready and not self.restore_claims():self._start_recovery()
        self.start_worker()

    def restore_claims(self):
        """Who asked for a door before a restart still counts as having asked, until valid video
        shows them out of view for 10 s as usual. 7.6.11 kept this one minute; 7.6.12 keeps it until
        that departure (the journal's door claims). True once restored; until then no request."""
        native=getattr(getattr(self.processor,'stream_observations',None),'native',None)
        restore=getattr(native,'restore_claims',None)
        if not callable(restore):
            self.claims_ready=self._claims_restored=True
            return True
        if not self.journal.ready:return False
        try:
            native.on_release=self.journal.release_later
            native.on_recovered=lambda camera:threading.Thread(
                target=self.journal.recovered,args=(camera,),daemon=True,name='access1-recovered').start()
            claims,lost=self.journal.claims(),self.journal.recovering()
            if lost is None:restore(claims)
            else:restore(claims,lost)
        except Exception:
            log.warning('Access1 door claims could not be restored after the restart; door requests wait')
            return False
        # Once per run: from here on the camera loops know who is there, the journal only follows.
        self.claims_ready=self._claims_restored=True
        return True

    def _report_security_once(self):
        """One exchange with Access1: FaceID's Secure setting and its door cameras, for the readers
        Access1 assigned them to. True when Access1's answer is in use."""
        with self._lock:
            transport=self.transport;secure=self.secure
        if transport is None:return False
        self._read_grants()
        if not self.grants_readable:
            log.error('Camera profiles cannot be read; door requests wait')
            return False
        instance=self.config['instance_id']
        try:
            pool=self._pool()
            answer=transport.report_security(instance,secure,pool)
            if pool is None and answer.pool_version==POOL_VERSION:
                # From now on this pairing always sends its pool, also to an Access1 that is
                # restored to an older version: assignments alone never open a door again.
                with self._lock:
                    if self.transport is not transport:return False     # disconnected or paired anew
                    pool=self._pool(create=True)
                answer=transport.report_security(instance,secure,pool)
        except DoorListError:
            self._block(transport,'access1_answer_invalid')
            return False
        except Exception as exc:
            # Access1 is out of reach: the last verified assignments stay, Access1 checks every
            # request itself. A refusal stops requests until an exchange succeeds.
            failure=self._result_failure(exc)
            if failure=='access1_http_401':self._reject(transport)
            elif failure=='access1_http_409':
                self._block(transport,'door_pool_outdated')
                self._keep_conflict(transport,pool['revision'] if pool else 0,getattr(exc,'revision',0))
            elif re.fullmatch('access1_http_4(?!08|29)[0-9]{2}',failure):self._block(transport,'access1_refused')
            return False
        if pool is None:
            self._block(transport,'access1_update_required')
            self.sync_mode='polling'
            return True
        with self._lock:
            if self.transport is not transport:return False  # paired anew while this answer was on its way
            lost=not self._may_ask()
            self._acknowledged={item['camera_id']:item['activation_id'] for item in pool['grants']}
            self._doors={camera_id:self._acknowledged[camera_id] for camera_id in answer}
            self._bindings=dict(answer.bindings)
            self.requests_enabled=answer.requests_enabled
            self.sync_block=self._rejected=None
            self.doors_verified=True
            self.sync_mode='events' if answer.sync_events else 'polling'
            self.synced_at=time.monotonic()
            if lost:self._authority=next(self._breaks)     # what was seen until now does not count
            if set(self._acknowledged.values())!=set(self._grants.values()):self.sync_now()
            if 'door_conflict' in self.config:
                atomic(self.path,{key:value for key,value in self.config.items() if key!='door_conflict'})
                del self.config['door_conflict'];self._conflict_unsaved=False
        self._resume_waiting()
        if self.ha_receipts:self.ha_receipts.ready(self)
        return True

    def _may_ask(self):
        """Access1's last word allows requests (whether FaceID itself is ready is `not_ready`)."""
        return self.doors_verified and self.sync_block is None and self._rejected is None and self.requests_enabled is True

    def _block(self,transport,reason):
        """7.6.16: Access1 answered, but not in a way that lets a request leave. The last doors stay
        on display; only a complete exchange, and then new pictures, open one again."""
        with self._lock:
            if self.transport is not transport:return
            changed=self.sync_block!=reason
            self.sync_block=reason;self.doors_verified=False
        if changed:log.error('Access1 door requests stop: %s',reason)

    @staticmethod
    def _valid_pool(value):
        return (isinstance(value,dict) and isinstance(value.get('pairing'),str) and type(value.get('revision')) is int
                and isinstance(value.get('grants'),dict))

    def _conflict(self):
        """The unsettled refusal of our list by the present Access1, or None."""
        conflict=self.config.get('door_conflict')
        return conflict if conflict and self.pairing is not None and conflict['pairing']==self.pairing else None

    def _keep_conflict(self,transport,sent,held):
        """Remember the refusal. An approved list is always above `revision`, so the refusal of a list
        that was still on its way when the administrator decided does not undo the decision."""
        with self._lock:
            if self.transport is not transport:return
            before=self._conflict() or {'revision':0,'approved':False}
            conflict={'pairing':self.pairing,'approved':before['approved'] and sent<=before['revision'],
                      'revision':max(sent,held,before['revision'])}
            if conflict!=before or self._conflict_unsaved:
                self.config['door_conflict']=conflict       # counts at once, also when the disk fails
                self._conflict_unsaved=True
                atomic(self.path,self.config)
                self._conflict_unsaved=False

    def _pool(self,*,create=False):
        """The door cameras to send, or None while this pairing has not shown that it takes them.
        Saved before it is sent; a changed pool gets a higher revision. The revision follows the
        clock, so that after restoring an old backup the administrator's next change counts again."""
        with self._lock:
            saved=self.config.get('door_pool') or {}
            pairing=self.pairing
            known=pairing is not None and saved.get('pairing')==pairing
            if not known and not create:return None
            grants={self.config['cameras'][name]:activation for name,activation in sorted(self._grants.items())
                    if name in self.config['cameras']}
            changed=not known or saved['grants']!=grants
            conflict=self._conflict()
            if known and conflict and not conflict['approved']:
                changed=False       # only the administrator's next switch replaces a newer list
            if changed:
                saved={'pairing':pairing,'grants':grants,
                       'revision':max(saved.get('revision',0) if known else 0,conflict['revision'] if conflict else 0,int(time.time()))+1}
                atomic(self.path,{**self.config,'door_pool':saved})
                self.config['door_pool']=saved
            return {'revision':saved['revision'],'grants':[
                {'camera_id':camera_id,'activation_id':activation} for camera_id,activation in saved['grants'].items()]}

    @property
    def pairing(self):
        """The present Access1 pairing, or None. A door permission counts for one pairing only."""
        return self._pairing_id() if self.transport is not None else None

    def grants_changed(self):
        """Called after every change of the camera profiles and of the pairing. The profiles may be
        locked then, so this never waits for this connector's own lock."""
        if self._read_grants():self.sync_now()

    def _read_grants(self):
        """Read which cameras may ask for a door; True when that changed."""
        before=self._grants,self.grants_readable
        profiles=getattr(self.processor,'camera_profiles',None)
        try:
            # Under the profiles' lock: an older read can never replace a newer one.
            with getattr(profiles,'_lock',None) or nullcontext():
                grants=dict(profiles.door_grants()) if profiles is not None else {}
                streams=profiles.restream_map() if profiles is not None else None
                if isinstance(streams,dict) and getattr(self.processor,'frigate',None) is not None:
                    # 7.6.18: before the camera counts, it is held to the approved Frigate stream.
                    self.processor.frigate.restream_overrides=streams
                self._grants=grants
                # Cameras were switched on and the whole file is gone: a fault, not "none".
                lost=not self._grants and profiles is not None and profiles.read_status()=={'status':'missing','fallback_used':True}
            saved=self.config.get('door_pool') or {}
            self.grants_readable=not (lost and saved.get('grants') and saved.get('pairing')==self.pairing)
            self.damaged_profile=None
        except Exception as exc:
            self._grants,self.grants_readable={},False
            self.damaged_profile=getattr(exc,'camera',None)
        if before[1]!=self.grants_readable:self._authority=next(self._breaks)
        return before!=(self._grants,self.grants_readable)

    @property
    def door_names(self):
        """Cameras that open a door: switched on here, and assigned to a reader by Access1 under
        this same activation. Worked out from memory each time, so a change counts at once."""
        doors,grants,cameras=self._doors or {},self._grants,self.config['cameras']
        return frozenset(name for name,activation in grants.items() if doors.get(cameras.get(name),'')==activation)

    def door_use(self,camera,enabled,*,end_local_only=False):
        """The administrator's switch for one camera."""
        if enabled and self.pairing is None:raise LookupError('Connect FaceID to Access1 first')
        if enabled and camera not in self.config['cameras']:self.directory()   # gives it its Access1 ID
        if enabled and camera not in self.config['cameras']:raise LookupError('Camera unavailable')
        self.processor.camera_profiles.set_door_use(camera,enabled,end_local_only=end_local_only)
        with self._lock:
            if self._conflict():
                approved={**self.config['door_conflict'],'approved':True}
                atomic(self.path,{**self.config,'door_conflict':approved})      # 7.6.20: counts once saved
                self.config['door_conflict']=approved;self._conflict_unsaved=False
                self.sync_now()
        if enabled and self.processor.frigate is not None:
            try:self.processor.camera_profiles.confirm_door_streams(self.processor.frigate)
            except Exception:log.warning('Camera %s waits until Frigate names its stream',camera)
        with self._lock:
            before=self.config.get('door_before') or []
            camera_id=self.config['cameras'].get(camera)
            if camera_id in before:
                self.config['door_before']=[item for item in before if item!=camera_id]
                atomic(self.path,self.config)
        self.grants_changed()
        log.warning('Access1 door use of camera %s: %s',camera,'ON' if enabled else 'OFF')
        return self.door_states().get(camera,{'state':'off','reason':None})

    def door_states(self):
        """What each door camera is waiting for: the installer's view, for every switched-on camera
        and every camera whose permission ended with another pairing or address."""
        profiles=getattr(self.processor,'camera_profiles',None)
        values=profiles.all() if profiles else {}
        if not isinstance(values,dict):return {}
        wait,doors,result=self.not_ready(),self.door_names,{}
        liveness=getattr(getattr(self.processor,'liveness',None),'enabled',False) is True
        missing=getattr(getattr(self.processor,'frigate',None),'door_stream_missing',lambda camera:False)
        for name in values:
            profile=profiles.get(name)
            if not profile.get('access1_door'):
                if profile.get('access1_door_lapsed'):result[name]={'state':'blocked','reason':'camera_changed'}
                continue
            stream=profile.get('observation_source','snapshots')!='snapshots'
            if not self.processor.camera_enabled(name):reason='camera_disabled'
            elif not liveness:reason='liveness_unavailable'
            elif stream and not profile.get('trust_local_video_network'):reason='local_network_trust_required'
            elif missing(name) is True:reason='camera_stream_missing'
            elif not stream and not self.camera_evidence_ready(strict=self.secure):reason='camera_transport_untrusted'
            else:reason=None if wait=='door_list_unconfirmed' else wait
            if reason:result[name]={'state':'blocked','reason':reason}
            elif name in doors and wait is None:result[name]={'state':'assigned','reason':None}
            elif wait or self._acknowledged.get(self.config['cameras'].get(name))!=self._grants.get(name):
                result[name]={'state':'waiting_sync','reason':wait}
            else:result[name]={'state':'waiting_assignment','reason':None}
        return result

    def _reject(self,transport):
        with self._lock:
            if self.transport is not transport or self._rejected is transport:return
            self._rejected=transport
        log.error('Access1 refused the FaceID credential; door requests stop until it is accepted or paired again')

    def sync_now(self):
        """Ask Access1 for its door list soon. Grants nothing by itself."""
        self._security_changed.set()

    def assignment(self,camera):
        """7.6.13: what this camera opens now; a new value with every reassignment, None when no
        door. Pictures taken under another assignment never count. Read without a lock."""
        if camera not in self.door_names:return None
        return self._bindings.get(self.config['cameras'].get(camera)),self._authority

    def _pairing_id(self):
        # Every pairing has its own service token. Only a digest is stored.
        origin,token=self.options.get('access1_url'),self.options.get('access1_token')
        return hashlib.sha256(f'{origin}\n{token}'.encode()).hexdigest() if origin and token else None

    def forget_door_cameras(self):
        """The pairing changes: no door requests until the new Access1 has sent its assignments.
        Permissions given for the old pairing no longer count (camera_profiles)."""
        with self._lock:
            self._doors=None;self._acknowledged={};self._bindings={}
            self.doors_verified=False;self.sync_block=None
            if self.config.pop('door_before',None) is not None:atomic(self.path,self.config)
        self.grants_changed()

    def _security_worker(self):
        while True:
            self._security_changed.clear()      # a change during the exchange causes one more
            started=time.monotonic()
            if self._security_changed.wait(self._sync_round()):
                time.sleep(max(0,started+SYNC_GAP_SECONDS-time.monotonic()))

    def _sync_round(self):
        """One exchange; returns the seconds until the next one when nothing happens before."""
        if self.transport is None:return SYNC_SECONDS      # pairing wakes this worker
        try:done=self._report_security_once()
        except Exception:
            log.exception('Access1 door camera update failed; retried')  # 7.6.12: keep running
            done=False
        if done:
            self.sync_failures=0
            return SYNC_SECONDS if self.sync_mode=='events' else POLL_SECONDS
        self.sync_failures+=1
        return SYNC_RETRY_SECONDS[min(self.sync_failures,len(SYNC_RETRY_SECONDS))-1]

    def connection_status(self):
        # Read-only diagnostic. Never finish pairing, send an identity or enable access.
        with self._connection_check_lock:
            transport=self.transport
            if transport is None:return {'state':'not_connected','requests_enabled':None}
            now=time.monotonic()
            cached=self._connection_check_cache
            if cached and cached[0] is transport and now-cached[1]<3:return dict(cached[2])
            try:
                result=transport.check_connection(self.config['instance_id'])
                value={'state':'connected','requests_enabled':result['requests_enabled']}
            except Exception:value={'state':'unavailable','requests_enabled':None}
            if self.transport is not transport:return {'state':'not_connected','requests_enabled':None}
            self._connection_check_cache=(transport,time.monotonic(),value)
            return dict(value)

    def start_worker(self):
        if not getattr(self,'_security_worker_started',False):
            self._security_worker_started=True
            threading.Thread(target=self._security_worker,daemon=True,name='access1-secure-status').start()
        self._security_changed.set()
        if not getattr(self,'_result_worker_started',False):
            self._result_worker_started=True
            threading.Thread(target=self._result_worker,daemon=True,name='access1-results').start()
        if not getattr(self,'_worker_started',False):
            threading.Thread(target=self._worker,daemon=True,name='access1-identities').start()
            self._worker_started=True

    def door_camera(self,camera):
        """Whether recognitions here ask for a door now: switched on in FaceID, assigned by Access1."""
        return camera in self.door_names and self.not_ready() is None

    def status(self):
        profiles=getattr(self.processor,'camera_profiles',None)
        values=profiles.all() if profiles else {}
        stream_cameras=[{'camera':name,'source':p.get('observation_source'),'trusted':p.get('trust_local_video_network') is True}
                        for name,p in (values.items() if isinstance(values,dict) else ())
                        if p.get('observation_source','snapshots')!='snapshots']
        return {'instance_id':self.config['instance_id'],'state':self.state,
                'enabled':self.transport is not None,'directory_running':bool(self.server and self.server.started),
                'camera_evidence_ready':self.camera_evidence_ready(),
                'local_stream_cameras':stream_cameras,
                'door_cameras':None if self._doors is None else sorted(self.door_names),
                'door_states':self.door_states(),
                'damaged_profile':self.damaged_profile,
                # Opened doors before 7.6.16 and nobody has decided about them since.
                'door_before':sorted(name for name,camera_id in self.config['cameras'].items()
                                     if camera_id in (self.config.get('door_before') or ())),
                # 'events': Access1 tells FaceID about changes; 'polling': asked every 10 seconds.
                'door_sync':{'mode':self.sync_mode,'failures':self.sync_failures,'requests_wait':self.not_ready(),
                             'requests_enabled':self.requests_enabled,
                             'age_seconds':None if self.synced_at is None else round(time.monotonic()-self.synced_at)},
                'secure':self.secure,
                'camera_submission_ready':self.camera_evidence_ready(strict=self.secure),
                'last_submission':self.last_submission,
                'note':'Assignments and access decisions belong to Access1. Configure Secure mode in the Access1 connector settings.'}

    def set_security(self,secure,risk_acknowledged,approved_by):
        if type(secure) is not bool or (secure is False and risk_acknowledged is not True):
            raise ValueError('Explicit risk approval is required to turn Secure off')
        with self._lock:
            atomic(self.security_path,{'secure':secure,'risk_acknowledged':not secure,
                                      'approved_by':approved_by,'updated_at':time.time()})
            self.secure=secure
        self._security_changed.set()
        log.warning('Access1 connector Secure mode changed: %s', 'ON' if secure else 'OFF')
        return {'secure':self.secure}

    def camera_evidence_ready(self,*,strict=True):
        """A source label alone cannot prove camera transport authentication."""
        frigate = getattr(self.processor, 'frigate', None)
        verify = getattr(getattr(frigate, 'session', None), 'verify', False)
        return bool(
            frigate is not None
            and str(getattr(frigate, 'base', '')).startswith('https://')
            and getattr(frigate, 'secure_mode', False) is True
            and (not strict or (getattr(frigate, 'verify_tls', False) is True
                 and (verify is True or isinstance(verify, str) and bool(verify))))
            and getattr(frigate, 'username', '')
            and getattr(frigate, 'password', '')
            and getattr(frigate, '_authenticated', False) is True
        )

    def person_id(self,slug,*,create=True):
        with self.gallery.assignment_lock:
            if create:
                present = (self.gallery.has_person(slug) if hasattr(type(self.gallery), 'has_person')
                           else slug in self.gallery.persons())
                if not present:raise ValueError('Person unavailable')
            root=self.gallery.persons_dir.resolve();folder=(root/slug).resolve()
            if folder.parent!=root or not folder.is_dir():raise ValueError('Person unavailable')
            path=folder/'access1-identity.json'
            if not path.exists():
                if not create:return None
                atomic(path,{'id':str(uuid4())})
            return str(UUID(json.loads(path.read_text(encoding='utf-8'))['id']))

    def _direct_cameras(self):
        profiles=getattr(self.processor,'camera_profiles',None)
        try:names=profiles.direct_cameras(require_readable=True) if profiles is not None else None
        except OSError:return None
        return {name for name in names if isinstance(name,str) and name} if isinstance(names,(list,tuple)) else None

    def _frigate_camera_names(self):
        response=self.processor.frigate.request('GET','/api/config',timeout=3)
        try:
            if response.status_code!=200:raise ValueError('Camera catalogue unavailable')
            cameras=response.json().get('cameras')
            if not isinstance(cameras,dict):raise ValueError('Camera catalogue unavailable')
            return cameras
        finally:response.close()

    def directory(self):
        configured=bool(self.processor.frigate.base.strip())
        frigate_names=set(self._frigate_camera_names()) if configured else set()
        direct=self._direct_cameras()
        visible=frigate_names | (direct or set())
        names=sorted(name for name in visible if self.processor.camera_enabled(name))
        with self._lock,self.gallery.assignment_lock:
            old=self.config['cameras']
            old_direct=set(self.config.get('direct_cameras',[]))
            # Retain identifiers belonging to a source whose catalogue is unavailable.
            retained=set() if configured else set(old) - old_direct
            if direct is None:
                retained.update(old_direct)
            # 7.1.0: a name that moves between a FaceID-only camera and a Frigate camera
            # is another physical camera; a new ID makes Access1 ask for its door again.
            # Only when both catalogues are known and ownership was recorded before.
            moved=set()
            if configured and direct is not None and 'direct_cameras' in self.config:
                moved={name for name in old if (name in old_direct and name in frigate_names)
                       or (name not in old_direct and name in direct and name not in frigate_names)}
            updated={name:(str(uuid4()) if name in moved else old.get(name) or str(uuid4()))
                     for name in visible | retained}
            direct_names=sorted((old_direct if direct is None else direct) - frigate_names)
            if updated!=old or direct_names!=sorted(old_direct):
                self.config.update(cameras=updated,direct_cameras=direct_names)
                atomic(self.path,self.config)
                self.sync_now()         # a camera that got another ID is another door camera
            people=[{'id':self.person_id(slug),'name':str(person['name'])[:200]}
                    for slug,person in self.gallery.persons().items()]
            return {'schema_version':'1.0','instance_id':self.config['instance_id'],
                    'people':people,'cameras':[{'id':updated[name],'name':name[:200]} for name in names]}

    def directory_app(self):
        from fastapi import FastAPI, Header, HTTPException, Response, Depends
        app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
        token=self.options.get('directory_token','')
        if not 32<=len(token)<=256:raise ValueError('Separate read-only token required')
        def directory_auth(response:Response,authorization:str=Header(default='')):
            response.headers['Cache-Control']='no-store'
            if not secrets.compare_digest(authorization.encode(),('Bearer '+token).encode()):raise HTTPException(401,'Authentication required')
        @app.get('/access1/v1/connection',dependencies=[Depends(directory_auth)])
        def connection_check():
            if self.transport is None:raise HTTPException(409,'Configure Access1 URL, service credential and CA; restart FaceID')
            try:return self.transport.check_connection(self.config['instance_id'])
            except Exception:raise HTTPException(502,'Access1 connection verification failed') from None
        @app.get('/access1/v1/directory',dependencies=[Depends(directory_auth)])
        def catalogue():
            try:
                data=self.directory()
                if len(json.dumps(data).encode())>262144:raise ValueError('size')
                return data
            except Exception:raise HTTPException(503,'Directory unavailable') from None
        # 7.6.13: Access1's message that a camera's door changed. It only wakes the list check.
        @app.post('/access1/v1/sync-needed',status_code=204,dependencies=[Depends(directory_auth)])
        def sync_needed():
            self.sync_now()
            return Response(status_code=204,headers={'Cache-Control':'no-store'})
        if edition.standalone():
            from . import access1_sightings
            access1_sightings.register(app, self, directory_auth, token)
        return app

    def start_directory(self):
        import uvicorn
        try:host=ipaddress.ip_address(socket.gethostbyname(self.options.get('bind_address','')))
        except (ValueError,OSError):raise ValueError('Configure the private addon interface') from None
        # Explicit trusted internal interface only; never wildcard/public/link-local.
        if not any(host in ipaddress.ip_network(net) for net in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')):
            raise ValueError('Configure the private addon interface')
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.options['tls_cert'],self.options['tls_key'])
        self.server=uvicorn.Server(uvicorn.Config(self.directory_app(),host=str(host),port=8601,
            ssl_certfile=self.options['tls_cert'],ssl_keyfile=self.options['tls_key'],
            access_log=False,log_level='error',limit_concurrency=8,timeout_keep_alive=2))
        self._directory_thread=threading.Thread(target=self.server.run,daemon=True,name='access1-directory')
        self._directory_thread.start()

    def enqueue(self,event):
        """Queue an identity request. Returns an Event set once the POST has
        started (or the request ended before it), so callers can hold their
        own database writes until then; None when nothing was queued."""
        if self.transport is None:
            self.last_submission={'state':'blocked','reason':'connector_disabled','ts':time.time()}
            self._capture(event,'access1_queue',state='blocked',reason='connector_disabled')
            return None
        reason=self.not_ready()
        if reason is not None:
            self._capture(event,'access1_queue',state='blocked',reason=reason)
            return None
        try:
            # Freeze identity at recognition time; a reused name must not retarget queued work.
            event=dict(event)
            event['_transport']=self.transport      # 7.6.13: never sent to another Access1
            event['_queued_monotonic']=time.perf_counter()
            gate=threading.Event()
            event['_post_gate']=gate
            with self._lock:
                event['person_id']=self.person_id(event.get('slug'))
                event['camera_id']=self.config['cameras'].get(event.get('camera'))
                event.setdefault('assignment',self.assignment(event.get('camera')))
            self._queue.put_nowait(event)
            self._capture(event,'access1_queue',state='queued')
            return gate
        except queue.Full:
            self._capture(event,'access1_queue',state='blocked',reason='identity_queue_full')
            log.warning('Access1 identity queue full; event not submitted')
        except Exception:
            self._capture(event,'access1_queue',state='blocked',reason='identity_unavailable')
            log.warning('Access1 identity unavailable; event not submitted')

    def _capture(self,event,stage,**fields):
        try:
            capture_emit(self.processor,event.get('event_id'),event.get('camera'),stage,
                         evidence_source=event.get('evidence_source'),**fields)
        except Exception:
            pass # Passive observation must never change authorization or retries.

    def _worker(self):
        while True:
            event=self._queue.get()
            try:
                self._timing(event,'submission_queue',event.get('_queued_monotonic',time.perf_counter()))
                self.present(event,defer=True)
            except Exception:log.warning('Access1 identity processing unavailable; no automatic replay')
            finally:
                self._release_post_gate(event)
                self._queue.task_done()

    @staticmethod
    def _release_post_gate(event):
        gate=event.get('_post_gate') if isinstance(event,dict) else None
        if gate is not None:gate.set()

    def present(self,event,*,defer=False):
        event=dict(event)
        event['_submission_monotonic']=time.monotonic()
        with self._lock:
            self._submission_sequence=getattr(self,'_submission_sequence',0)+1
            event['_submission_order']=self._submission_sequence
        try:
            result=self._present(event,defer=defer)
        except Exception:
            with self._lock:
                if event['_submission_order']>=getattr(self,'_last_submission_order',0):
                    self._last_submission_order=event['_submission_order']
                    self.last_submission={'state':'blocked','reason':'processing_failed','ts':time.time()}
            self._capture(event,'access1_result',state='blocked',reason='processing_failed')
            raise
        return self._record_submission(event,result)

    def _record_submission(self,event,result):
        self._capture(event,'access1_result',state=result.get('state'),reason=result.get('reason'),
                      execution_confirmed=result.get('execution_confirmed'),
                      door_open_confirmed=result.get('door_open_confirmed'),
                      elapsed_ms=max(0,time.monotonic()-event.get('_submission_monotonic',time.monotonic()))*1000)
        manager=getattr(self.processor,'stream_observations',None)
        if manager is not None and event.get('evidence_source')=='bounded_local_stream':
            manager.receipt(event,result)
        # A quick result may finish before the submitter records pending.
        # Never replace a terminal receipt with that late pending display.
        # 7.6.12: read before taking the connector lock; requests never wait for the journal here.
        journal_state=self.journal.state(result.get('request_id')) if result.get('state')=='pending' else None
        with self._lock:
            if journal_state is not None and journal_state!='pending':return result
            # 7.6.13: the result may have arrived after that look at the journal.
            last=self.last_submission or {}
            if (result.get('state')=='pending' and last.get('request_id')==result.get('request_id')
                    and last.get('state')!='pending'):return result
            evidence_ts=event.get('evidence_ts')
            evidence_age=(round(time.time()-evidence_ts,3)
                          if isinstance(evidence_ts,(int,float)) and math.isfinite(evidence_ts) else None)
            if event.get('_submission_order',0)>=getattr(self,'_last_submission_order',0):
                self._last_submission_order=event.get('_submission_order',0)
                self.last_submission={**result,'ts':time.time(),'face_event_id':event.get('event_id'),
                                  'evidence_source':event.get('evidence_source'),'evidence_age_seconds':None if event.get('evidence_source')=='bounded_local_stream' else evidence_age,
                                  'evidence_trust':'local_network' if event.get('evidence_source')=='bounded_local_stream' else 'snapshot',
                                  'event_ended':bool(event.get('event_ended')),
                                  'liveness_confirmed':event.get('liveness_confirmed') is True}
            log.info('Access1 submission event=%s state=%s reason=%s source=%s %s=%s ended=%s live=%s',
                     event.get('event_id'),result.get('state'),result.get('reason',''),
                     event.get('evidence_source'),'recognition_age_seconds' if event.get('evidence_source')=='bounded_local_stream' else 'age_seconds',evidence_age,bool(event.get('event_ended')),
                     event.get('liveness_confirmed') is True)
            return result

    @staticmethod
    def _snapshot_guard_valid(event):
        guard = event.get('_snapshot_guard')
        try:
            return callable(guard) and guard() is True
        except Exception:
            return False

    def _present(self,event,*,defer=False):
        prepare_started=time.perf_counter()
        stream = event.get('evidence_source') == 'bounded_local_stream'
        if ENTRY8_DOOR:
            bridge = self.ha_receipts
            visit = event.get('path_visit')
            frames = event.get('liveness_frames')
            if (not stream or event.get('native') is not True or event.get('event_ended')
                    or not event.get('stream_proof') or type(frames) is not int or frames < 3
                    or not isinstance(visit, str) or not visit.strip() or len(visit) > 256
                    or not bridge or not bridge.pins or event.get('camera') != bridge.camera
                    or event.get('slug') not in bridge.slugs
                    or bridge.pins[1].get(event['slug']) != event.get('person_id')):
                return {'state':'blocked','reason':'entry8_door_scope'}
        if stream:
            manager=getattr(self.processor,'stream_observations',None)
            remaining,reason=manager.evidence(event) if manager else (None,'stream_observer_unavailable')
            if remaining is None:return {'state':'blocked','reason':reason}
            evidence_ts=event.get('evidence_ts')
            if (not self.transport or not event.get('event_id') or event.get('liveness_confirmed') is not True
                    or type(evidence_ts) not in (int,float) or not math.isfinite(evidence_ts)):
                return {'state':'blocked','reason':'stream_evidence_invalid'}
            expires_at=min(time.time()+remaining,evidence_ts+10)
            if expires_at<=max(time.time(),evidence_ts):return {'state':'blocked','reason':'evidence_expired'}
            manager.submitting(event)
        else:
            profiles=getattr(self.processor,'camera_profiles',None)
            profile=profiles.get(event.get('camera')) if profiles else {}
            if isinstance(profile,dict) and profile.get('observation_source','snapshots')!='snapshots':
                return {'state':'blocked','reason':'camera_source_changed'}
            if not self.camera_evidence_ready(strict=self.secure):
                return {'state':'blocked','reason':'camera_transport_untrusted'}
            evidence_ts=event.get('evidence_ts')
            fresh=(isinstance(evidence_ts,(int,float)) and math.isfinite(evidence_ts)
                   and 0<=time.time()-evidence_ts<10 and event.get('evidence_source')=='secure_live_snapshot'
                   and not event.get('event_ended'))
            if not self.transport or not fresh or event.get('liveness_confirmed') is not True or not event.get('event_id'):
                if not self.transport:reason='connector_disabled'
                elif not event.get('event_id'):reason='event_id_missing'
                elif event.get('evidence_source')!='secure_live_snapshot':reason='evidence_not_live'
                elif event.get('event_ended'):reason='event_already_ended'
                elif not fresh:reason='evidence_expired_or_missing'
                else:reason='liveness_unconfirmed'
                return {'state':'blocked','reason':reason}
            if not self._snapshot_guard_valid(event):
                return {'state':'blocked','reason':'live_context_changed'}
            expires_at=evidence_ts+10
        transport=self.transport
        if event.get('_transport',transport) is not transport:
            return {'state':'blocked','reason':'access1_connector_changed'}
        reason=self.not_ready()
        if reason is not None:return {'state':'blocked','reason':reason}
        with self._lock:
            camera_id=self.config['cameras'].get(event.get('camera'))
            if not self.processor.camera_enabled(event.get('camera')):
                return {'state':'blocked','reason':'camera_disabled'}
            if not camera_id or camera_id!=event.get('camera_id'):return {'state':'blocked','reason':'refresh_camera_directory'}
            if not self.door_camera(event.get('camera')):return {'state':'blocked','reason':'camera_not_on_a_door'}
            if event.get('assignment',self.assignment(event.get('camera')))!=self.assignment(event.get('camera')):
                return {'state':'blocked','reason':'camera_reassigned'}
            assignment=self.assignment(event.get('camera'))
            binding=self._bindings.get(camera_id)
            person_id=self.person_id(event.get('slug'))
            if person_id!=event.get('person_id'):return {'state':'blocked','reason':'identity_changed'}
            request_id=door_event_id(self.config['instance_id'],event['event_id'],person_id,camera_id)
        payload=recognition_payload(self.config['instance_id'],request_id,person_id,camera_id,
                                    evidence_ts,expires_at,event,binding)
        self._timing(event,'access1_pre_insert',prepare_started)
        insert_started=time.perf_counter()
        # WAL + NORMAL: atomic and crash-safe, no disk flush before the POST. Only a power cut at
        # this instant could drop the row; nothing replays. 7.2.1: never wait past the evidence
        # window; a stale request is refused anyway, so say why, now.
        reserved=self.journal.reserve(request_id,event['event_id'],payload,camera=event.get('camera'),
            slug=event.get('slug'),seconds=max(0.05,min(10.0,expires_at-time.time())),
            claim=event.get('native',stream), **({'visit': visit} if ENTRY8_DOOR else {}))
        self._timing(event,'access1_attempt_insert',insert_started)
        if reserved=='busy':return {'state':'blocked','reason':'database_busy'}
        if reserved=='duplicate':return {'state':'duplicate','request_id':request_id}
        if reserved=='held':return {'state':'blocked','reason':'same_person_at_door'}
        result=None
        failure_reason=None
        started=time.perf_counter()
        if stream:
            remaining,reason=manager.evidence(event)
            with self._lock:
                unchanged=(self.config['cameras'].get(event.get('camera'))==camera_id and self.person_id(event.get('slug'))==person_id)
            if remaining is None or not unchanged or time.time()>=expires_at:
                reason=reason if remaining is None else 'mapping_or_expiry_changed'
                self.journal.update(request_id,'blocked',{'reason':reason})
                return {'state':'blocked','reason':reason,'request_id':request_id}
        self._timing(event,'access1_pre_post',prepare_started)
        walk = getattr(self.processor, 'setup_walk_test', None)
        delivery = walk.delivery(event.get('camera')) if walk is not None else nullcontext(True)
        with delivery as allowed:
            reason = 'walk_test_active' if not allowed else None
            if allowed:
                # 7.6.12: the journal and the delivery guard may have waited, so everything is
                # checked again. 7.6.13: what may wait (gallery lock, identity file) comes first;
                # the person at the camera is checked last, and after that only memory is read.
                with self._lock:
                    unchanged=(self.processor.camera_enabled(event.get('camera'))
                               and self.config['cameras'].get(event.get('camera'))==camera_id
                               and self.person_id(event.get('slug'))==person_id
                               and self._still_granted(event.get('camera')))
                if stream:
                    remaining,why=manager.evidence(event)
                    if remaining is None:reason=why
                # Frozen enqueue flags cannot prove that the same person/event
                # remains current after queueing and database work.
                elif not self._snapshot_guard_valid(event):reason='live_context_changed'
                elif not self.camera_evidence_ready(strict=self.secure):reason='camera_transport_untrusted'
                if reason is None:
                    if not evidence_ts<=time.time()<expires_at:
                        reason='evidence_expired' if stream else 'evidence_expired_or_missing'
                    elif self.transport is not transport:reason='access1_connector_changed'
                    elif ENTRY8_DOOR and (self.ha_receipts is not bridge or not bridge.pins
                                          or bridge._scope(self) != bridge.pins):
                        reason='entry8_door_scope'
                    elif not unchanged:reason='mapping_or_camera_changed'
                    else:
                        reason=self.not_ready()
                        if reason is None and self.assignment(event.get('camera'))!=assignment:
                            reason='camera_reassigned' if event.get('camera') in self.door_names else 'mapping_or_camera_changed'
            if reason:
                self._release_post_gate(event)
                self.journal.update(request_id,'blocked',{'reason':reason})
                return {'state':'blocked', 'reason':reason, 'request_id':request_id}
            self._capture(event,'access1_post_started',state='submitting')
            self._release_post_gate(event)
            sent=time.perf_counter()
            try:result=transport.call('POST',request_id,payload)
            except Exception as exc:failure_reason=self._result_failure(exc)
            received=time.perf_counter()
        self._timing(event,'access1_post_http',sent)
        self._timing(event,'access1_post',started)
        if failure_reason in ('access1_http_401','access1_http_422'):
            return self._refused(event,request_id,transport,failure_reason)
        self._capture(event,'access1_post_response',state=result.get('status') if isinstance(result,dict) else 'unconfirmed',
                      reason=failure_reason)
        job={'event':event,'request_id':request_id,'result':result,
             'failure_reason':failure_reason,'transport':transport,
             'deadline':min(expires_at,time.time()+8),
             'monotonic_deadline':time.monotonic()+max(0,min(expires_at-time.time(),8)),
             'started':started,'pending_since':received if self._pending(result) else None,
             'sent':sent,'first_response':received if result is not None else None}
        self._observe_reply(job,received)
        if defer and self._pending(result):
            try:
                self._result_queue.put_nowait(job)
                return {'state':'pending','request_id':request_id,'reason':'access1_result_pending'}
            except queue.Full:
                job['failure_reason']='access1_result_queue_full'
                return self._finish_result(job)
        while True:
            summary=self._poll_result(job)
            if summary is not None:return summary

    def _still_granted(self,camera):
        """The stored permission itself, also when the profiles changed without telling anybody."""
        try:return self.processor.camera_profiles.door_grants().get(camera)==self._grants.get(camera,'')
        except Exception:return False

    def _refused(self,event,request_id,transport,failure):
        """7.6.13: Access1 refused the request itself (credential, or a field it does not know), so
        it did nothing. Final here: no result is asked for and the request is never repeated.
        7.6.16: the next request waits for a complete exchange and always names its assignment."""
        reason=failure
        if failure=='access1_http_401':
            reason='access1_credentials_invalid'
            self._reject(transport)
        else:
            with self._lock:
                if self.transport is transport:self.doors_verified=False
        self.sync_now()
        self._capture(event,'access1_post_response',state='blocked',reason=failure)
        self.journal.update(request_id,'blocked',{'reason':reason})
        return {'state':'blocked','reason':reason,'request_id':request_id}

    @staticmethod
    def _pending(result):
        # 'unconfirmed': the door's executor has the command and has not answered yet. Ask until
        # the deadline (7.6.10); only then is it the result.
        return result is None or result.get('status') in ('pending','dispatched','unconfirmed')

    def _timing(self,event,stage,started):
        seconds=max(0,time.perf_counter()-started)
        self._capture(event,stage,elapsed_ms=seconds*1000)
        recorder=getattr(self.processor,'record_timing',None)
        if callable(recorder):recorder(stage,seconds)
        if getattr(self.processor,'timing_diagnostics',False) is True:
            log.info('timing event=%s stage=%s elapsed_ms=%.1f',event.get('event_id'),stage,seconds*1000)

    def _observe_reply(self,job,received):
        """Time what this connector actually observed, never infer contact or pulse times."""
        reply=job.get('result')
        if not isinstance(reply,dict) or 'sent' not in job:return
        job['last_response']=received
        for name,seen in (('dispatch',reply.get('status')=='dispatched'),
                          ('execution',reply.get('execution_confirmed') is True)):
            if seen and name not in job:
                job[name]=received
                self._capture(job['event'],'access1_first_'+name+'_report',
                              duration_ms=max(0,received-job['sent'])*1000)

    def _result_delay(self,job,now):
        polls=job.get('polls',0)
        delay=RESULT_POLL_SECONDS[min(polls,len(RESULT_POLL_SECONDS)-1)]
        event=job['event']
        bridge=self.ha_receipts
        if (bridge and bridge.pins and event.get('native') is True
                and event.get('camera')==bridge.camera and event.get('slug') in bridge.slugs
                and event.get('evidence_source')=='bounded_local_stream'
                and event.get('liveness_confirmed') is True and not job.get('failure_reason')
                and 'sent' in job and polls<len(ENTRY8_RESULT_OFFSETS)):
            elapsed=now-job['sent']
            if ENTRY8_DOOR and bridge.each_grant and elapsed>=0:
                # Absolute offsets avoid accumulating GET and queue latencies.
                # Skip missed slots instead of issuing a burst of catch-up GETs.
                return next((t-elapsed for t in ENTRY8_RESULT_OFFSETS[polls:]
                             if t>=elapsed+.015),delay)
            # Most receipts follow an integer-second pulse. Check near those boundaries
            # without raising the rate for the entire wait or adding extra workers.
            if 0<=elapsed<.25:delay=.08
            elif ENTRY8_DOOR and 1.25 <= elapsed < 1.8:
                delay=.08
            elif .25<=elapsed<3.4:
                boundary=math.floor(elapsed+.16)
                if boundary and elapsed-boundary<.28:delay=.08
                else:delay=min(delay,max(.08,boundary+1-elapsed-.07))
            return max(0,delay-max(0,now-job.get('last_response',now)))
        return delay

    def _poll_result(self,job):
        if not self._pending(job['result']):return self._finish_result(job)
        # Reconciliation is GET-only and bound to the original connector.
        # Re-pairing must never send an old request to a new destination.
        if self.transport is not job['transport']:
            job.update(result=None,failure_reason='access1_connector_changed')
            return self._finish_result(job)
        remaining=min(job['deadline']-time.time(),job['monotonic_deadline']-time.monotonic())
        if remaining<=0:return self._finish_result(job)
        # Queue time counts towards the interval. Never replay an uncertain POST.
        delay=self._result_delay(job,time.perf_counter())
        job['polls']=job.get('polls',0)+1
        if delay>0:time.sleep(min(delay,remaining))
        if self.transport is not job['transport']:
            job.update(result=None,failure_reason='access1_connector_changed')
            return self._finish_result(job)
        if time.time()>=job['deadline'] or time.monotonic()>=job['monotonic_deadline']:
            return self._finish_result(job)
        started=time.perf_counter()
        try:job['result']=job['transport'].call('GET',job['request_id'])
        except Exception as exc:
            job['failure_reason']=self._result_failure(exc)
            return self._finish_result(job)
        finally:self._timing(job['event'],'access1_get',started)
        reply=job['result']
        self._observe_reply(job,time.perf_counter())
        self._capture(job['event'],'access1_poll_response',
                      state=reply.get('status') if isinstance(reply,dict) else 'unconfirmed')
        return None if self._pending(job['result']) else self._finish_result(job)

    def _result_worker(self):
        while True:self._result_once()

    def _result_once(self):
        job=self._result_queue.get()
        try:
            result=self._poll_result(job)
            if result is None:
                try:self._result_queue.put_nowait(job)
                except queue.Full:
                    job['failure_reason']='access1_result_queue_full'
                    result=self._finish_result(job)
            if result is not None:self._record_submission(job['event'],result)
        except Exception:
            log.warning('Access1 result tracking unavailable; no automatic replay')
            job.update(result=None,failure_reason='access1_result_tracking_failed')
            try:self._record_submission(job['event'],self._finish_result(job))
            except Exception:log.warning('Access1 result could not be persisted; access remains unconfirmed')
        finally:self._result_queue.task_done()

    def _finish_result(self,job):
        result,request_id,failure_reason=job['result'],job['request_id'],job['failure_reason']
        if job.get('pending_since') is not None:
            self._timing(job['event'],'access1_pending_wait',job['pending_since'])
        self._timing(job['event'],'access1_result_total',job['started'])
        state=result.get('status') if result else 'unconfirmed'
        if state in ('pending','dispatched'):state='unconfirmed'
        if (state in ('relay_activated','completed') and 'last_response' in job
                and job.get('first_response') is not None):
            # Persist receipt timing locally, never in the authorization payload.
            result=dict(result, faceid_timing_ms={
                name:round(max(0,job[name]-job['sent'])*1000)
                for name in ('first_response','dispatch','execution','last_response') if name in job})
        recorded=self.journal.update(request_id,state,result)
        if recorded and self.ha_receipts and state=='relay_activated':
            self.ha_receipts.publish(self,job)
        if result and result.get('reason') in OUTDATED_REASONS:self.sync_now()
        if failure_reason=='access1_http_401':
            self._reject(job['transport']);self.sync_now()
        summary={'state':state,'request_id':request_id}
        if result:
            reason=result.get('reason')
            if isinstance(reason,str) and re.fullmatch(r'[A-Za-z0-9_:-]{1,120}',reason):
                summary['reason']=reason
            for key in ('execution_confirmed','door_open_confirmed'):
                if type(result.get(key)) is bool:summary[key]=result[key]
        if state=='unconfirmed':
            summary.setdefault('reason',failure_reason or 'access1_result_pending')
        return summary

    @staticmethod
    def _result_failure(exc):
        # Categorize locally; never log exception text containing credentials/body.
        message=str(exc)
        if re.fullmatch(r'access1_http_[0-9]{3}',message):return message
        if message=='access1_response_oversized':return message
        if isinstance(exc,ssl.SSLError):return 'access1_transport_unavailable'   # some are a ValueError too
        if isinstance(exc,ValueError):return 'access1_result_invalid'
        return 'access1_transport_unavailable'

    def recent(self):
        return self.journal.recent(100)


def register_access1_routes(app,processor,gallery,data_dir):
    from fastapi import Depends, Response
    from .access1_admin import require_pairing_admin
    integration=getattr(processor,'access1',None)
    if integration is None:return
    from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool
    class SecuritySettings(BaseModel):
        model_config=ConfigDict(extra='forbid')
        secure:StrictBool
        risk_acknowledged:StrictBool=False
    @app.post('/api/access1/security')
    def security_settings(body:SecuritySettings,response:Response,user_id=Depends(require_pairing_admin)):
        from fastapi import HTTPException
        response.headers['Cache-Control']='no-store'
        try:return integration.set_security(body.secure,body.risk_acknowledged,user_id)
        except ValueError as error:raise HTTPException(400,str(error)) from None

    class DoorUse(BaseModel):
        model_config=ConfigDict(extra='forbid')
        camera:str=Field(min_length=1,max_length=128)
        enabled:StrictBool
        end_local_only:StrictBool=False
    @app.post('/api/access1/door-camera',dependencies=[Depends(require_pairing_admin)])
    def door_camera_use(body:DoorUse,response:Response):
        from fastapi import HTTPException
        from .camera_profiles import LocalOnlyCamera
        response.headers['Cache-Control']='no-store'
        known=set(processor.camera_profiles.all())|set(integration.config['cameras'])
        if body.camera not in known:raise HTTPException(404,'Unknown camera')
        try:return integration.door_use(body.camera,body.enabled,end_local_only=body.end_local_only)
        except LocalOnlyCamera:raise HTTPException(409,'local_only') from None
        except LookupError:raise HTTPException(409,'access1_not_connected' if integration.pairing is None else 'camera_unavailable') from None
        except ValueError as error:raise HTTPException(400,str(error)) from None
        except Exception:raise HTTPException(503,'Camera settings are unavailable') from None

    class PairCode(BaseModel):
        model_config=ConfigDict(extra='forbid')
        code:SecretStr=Field(min_length=100,max_length=16000)
    @app.post('/api/access1/pairing/submit',dependencies=[Depends(require_pairing_admin)])
    def pairing_submit(body:PairCode,response:Response):
        from .access1_pairing import submit
        response.headers['Cache-Control']='no-store'
        return submit(integration,body.code.get_secret_value())
    @app.post('/api/access1/pairing/finish',dependencies=[Depends(require_pairing_admin)])
    def pairing_finish(response:Response):
        from .access1_pairing import finish
        response.headers['Cache-Control']='no-store'
        return finish(integration)
    @app.post('/api/access1/pairing/disconnect',dependencies=[Depends(require_pairing_admin)])
    def pairing_disconnect(response:Response):
        from .access1_pairing import disconnect
        response.headers['Cache-Control']='no-store'
        return disconnect(integration)
    @app.get('/api/access1/pairing/admin')
    def pairing_admin(response:Response,user_id=Depends(require_pairing_admin)):
        response.headers['Cache-Control']='no-store'
        return {'administrator':True}
    @app.get('/api/access1/connection')
    def access1_connection(response:Response):
        response.headers['Cache-Control']='no-store'
        return integration.connection_status()

    @app.get('/api/access1')
    def access1_status(event_id: str | None = None):
        if event_id is None:
            return {**integration.status(),'attempts':integration.recent()}
        audit = getattr(processor, 'audit', None)
        events = audit.visit_events(event_id) if audit else [event_id]
        return {'door_cameras': integration.status().get('door_cameras'),
                'visit_count': len(events), 'attempts': integration.journal.visit_attempts(events)}
