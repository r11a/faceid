"""Bounded HTTPS transport for identity events, never door commands."""
import http.client
import json
import ssl
from urllib.parse import urlsplit
from uuid import UUID


POOL_VERSION=1
MAX_DOORS=64


class DoorListError(ValueError):
    """Access1 answered, but not with a complete and valid list of its door cameras."""


class DoorList(list):
    """Access1's door camera IDs: those of the pool this FaceID sent that have a reader.

    `sync_events`: Access1 reached this FaceID with its last change message, so the list need not
    be asked for every 10 seconds. `bindings`: camera ID -> an identifier of its present
    assignment, new with every reassignment. `requests_enabled`: door requests are on in Access1.
    `pool_version`: Access1 takes FaceID's pool of door cameras (7.6.16)."""
    pool_version=None
    sync_events=False
    requests_enabled=None
    bindings={}


class Transport:
    def __init__(self,url,token,ca,*,paired=False):
        target=urlsplit(url)
        if (target.scheme!='https' or not target.hostname or target.username or target.password or
                target.path not in ('','/') or target.query or target.fragment):
            raise ValueError('Access1 must be an HTTPS origin')
        if not token.startswith('acs_face_') or not 32<=len(token)<=200:raise ValueError('Service token required')
        self.host,self.port,self.token=target.hostname,target.port or 443,token
        self.context=ssl.create_default_context(cafile=ca or None)
        if paired:self.context.verify_flags|=ssl.VERIFY_X509_PARTIAL_CHAIN

    def call(self,method,event_id,payload=None):
        event_id=str(UUID(event_id))
        path='/faceid/v1/events'+('/'+event_id if method=='GET' else '')
        result=self._request(method,path,payload)
        if (result.get('event_id')!=event_id or result.get('source')!='faceid' or
                result.get('status') not in ('pending','accepted','denied','cancelled','expired','unconfirmed','dispatched','completed','failed','relay_activated','blocked','expired_unconfirmed')):
            raise ValueError('Unexpected Access1 result')
        return {key:result.get(key) for key in ('event_id','request_id','status','reason','execution_confirmed','door_open_confirmed')}

    def report_security(self,instance_id,secure,pool=None):
        """Report the trust setting and, to an Access1 that takes it, the door cameras of this
        FaceID. Returns Access1's assignments. Without `pool` this only asks whether it does."""
        payload={'schema_version':1,'instance_id':str(UUID(instance_id)),'secure':secure}
        if pool is not None:payload['door_pool']=pool
        try:result=self._request('POST','/faceid/v1/secure-status',payload,{'X-FaceID-Sync':'1'})
        except ssl.SSLError:raise       # no answer of Access1; some of these are a ValueError too
        except ValueError as exc:
            if str(exc).startswith('access1_http_'):raise
            raise DoorListError('Access1 sent no readable answer') from None
        if (result.get('instance_id')!=payload['instance_id'] or result.get('status')!='status_received'):
            raise DoorListError('Unexpected Access1 status acknowledgement')
        value=DoorList()
        version=result.get('door_pool_version')
        value.pool_version=version if type(version) is int else None
        if pool is None:return value
        doors,bindings=result.get('door_cameras'),result.get('camera_bindings')
        granted={item['camera_id'] for item in pool['grants']}
        revision=result.get('door_pool_revision')
        if (value.pool_version!=POOL_VERSION or type(revision) is not int or revision!=pool['revision']
                or type(result.get('requests_enabled')) is not bool or type(result.get('sync_events')) is not bool
                or not isinstance(doors,list) or len(doors)>MAX_DOORS or not all(isinstance(item,str) for item in doors)
                or len(set(doors))!=len(doors) or not set(doors)<=granted
                or not isinstance(bindings,dict) or set(bindings)!=set(doors)
                or not all(isinstance(item,str) and 0<len(item)<=100 for item in bindings.values())):
            raise DoorListError('Access1 sent no valid door camera list')
        value.extend(sorted(doors))
        value.bindings=dict(bindings)
        value.sync_events,value.requests_enabled=result['sync_events'],result['requests_enabled']
        return value

    @staticmethod
    def _pool_revision(raw):
        """The revision Access1 holds, as it says when it refuses an older pool, or 0."""
        try:
            value=json.loads(raw)
            value=value.get('door_pool_revision',(value.get('detail') or {}).get('door_pool_revision'))
            return value if type(value) is int and 0<value<2**53 else 0
        except (ValueError,AttributeError):return 0

    def check_connection(self,instance_id):
        result=self._request('GET','/faceid/v1/connection')
        if (result.get('instance_id')!=str(UUID(instance_id))
                or result.get('status')!='connection_verified'
                or type(result.get('requests_enabled')) is not bool):
            raise ValueError('Unexpected Access1 connection result')
        return {key:result[key] for key in ('instance_id','status','requests_enabled')}

    def _request(self,method,path,payload=None,extra=None):
        connection=http.client.HTTPSConnection(self.host,self.port,timeout=2,context=self.context)
        try:
            connection.request(method,path,body=json.dumps(payload,separators=(',',':')) if payload else None,
                headers={'Authorization':'Bearer '+self.token,'Content-Type':'application/json',**(extra or {})})
            response=connection.getresponse();raw=response.read(16385)
            if response.status!=200:
                failure=ValueError('access1_http_'+str(response.status))
                if response.status==409:failure.revision=self._pool_revision(raw)
                raise failure
            if len(raw)>16384:raise ValueError('access1_response_oversized')
            result=json.loads(raw)
            if not isinstance(result,dict):raise ValueError('Unexpected Access1 response')
            return result
        finally:connection.close()
