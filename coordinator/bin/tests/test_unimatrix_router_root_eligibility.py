"""Prepared offline fixtures; no CLI, socket, live DB, process or model calls."""
import asyncio,importlib.util,json,os,sqlite3
from pathlib import Path
from types import SimpleNamespace
import pytest

_BIN=Path(__file__).resolve().parent
if not (_BIN/'unimatrix-peer-router.py').is_file(): _BIN=_BIN.parent

spec=importlib.util.spec_from_file_location('router1360',_BIN/'unimatrix-peer-router.py')
R=importlib.util.module_from_spec(spec);spec.loader.exec_module(R)
ROOT='01a1b63b-acfb-78d1-86f2-a74ad6ca4572'
CHILD='01a1b821-54be-7281-a3c1-cfc39dd82854'
UNKNOWN='11111111-1111-4111-8111-111111111111'
# Actual local SQLite fields relayed by root; the UUID is the child's target,
# not a parent address. No test infers parent routing from this payload.
CHILD_SOURCE=json.dumps({'subagent':{'thread_spawn':{'parent_thread_id':ROOT,'depth':1,'agent_path':'/root/headless_backend','agent_nickname':'Gibbs','agent_role':None}}})
def rows(cwd):
 return {ROOT:{'id':ROOT,'cwd':str(cwd),'source':'vscode','thread_source':'user','agent_path':None},CHILD:{'id':CHILD,'cwd':str(cwd),'source':CHILD_SOURCE,'thread_source':'subagent','agent_path':'/root/headless_backend'}}

@pytest.mark.parametrize('source',['vscode','cli','"vscode"'])
def test_explicit_user_source_is_positive_not_lock_inference(source) -> None:
 assert R.codex_is_sendable_root({'source':source,'thread_source':'user','agent_path':None})

@pytest.mark.parametrize('metadata',[{}, {'source':None},{'source':'unknown'},{'source':'appServer'},{'source':'exec'}, {'source':'{broken'}, {'source':'[]'},{'source':'1'}, {'source':{'new_kind':'user'}}, {'source':'vscode','thread_source':'unknown'},{'source':'vscode','thread_source':'subagent'}, {'source':'vscode','agent_path':'/root/child'}])
def test_unknown_or_contradictory_metadata_fails_closed(metadata) -> None:
 assert R.codex_is_sendable_root(metadata) is False

@pytest.mark.parametrize('metadata',[{'source':CHILD_SOURCE,'thread_source':'subagent','agent_path':'/root/headless_backend'},{'source':json.loads(CHILD_SOURCE)},{'source':'subagent'},{'thread_source':'subagent'},{'source':'vscode','agent_path':'/root/child'}])
def test_actual_child_and_existing_supported_child_discriminators(metadata) -> None:
 assert R.codex_is_subagent(metadata) is True
 assert R.codex_is_sendable_root(metadata) is False

def test_real_sqlite_schema_reader_preserves_discriminators_read_only(tmp_path: Path) -> None:
 db=tmp_path/'state_5.sqlite'
 with sqlite3.connect(db) as conn:
  conn.execute('CREATE TABLE threads(id TEXT,cwd TEXT,source TEXT,thread_source TEXT,agent_path TEXT)')
  for row in rows(tmp_path).values():conn.execute('INSERT INTO threads VALUES(?,?,?,?,?)',tuple(row.values()))
 before=db.read_bytes();got=R.codex_thread_metadata(tmp_path)
 assert got==rows(tmp_path) and db.read_bytes()==before
 assert R.codex_is_sendable_root(got[ROOT]) and not R.codex_is_sendable_root(got[CHILD])

def test_old_sqlite_schema_missing_source_is_not_assumed_root(tmp_path: Path) -> None:
 with sqlite3.connect(tmp_path/'state_4.sqlite') as conn:
  conn.execute('CREATE TABLE threads(id TEXT,cwd TEXT)');conn.execute('INSERT INTO threads VALUES(?,?)',(ROOT,str(tmp_path)))
 assert R.codex_is_sendable_root(R.codex_thread_metadata(tmp_path)[ROOT]) is False


def test_discovery_reads_metadata_only_for_unclaimed_held_locks(tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    locks.mkdir()
    for target in (ROOT, CHILD, UNKNOWN):
        (locks / (target + ".lock")).touch()
    held = set()
    queries = []
    monkeypatch.setattr(R, "lock_held", lambda path: Path(path).stem in held)
    def metadata(home, targets):
        queries.append(tuple(targets))
        return {CHILD: rows(tmp_path)[CHILD]}
    monkeypatch.setattr(R, "codex_thread_metadata", metadata)
    assert R.load_lock_peers(locks, "codex") == [] and not queries
    held.update((ROOT, CHILD))
    assert R.load_lock_peers(locks, "codex", taken_targets={ROOT}) == []
    assert queries == [(CHILD,)]

@pytest.fixture
def router(tmp_path: Path,monkeypatch: pytest.MonkeyPatch):
 metadata=rows(tmp_path);monkeypatch.setattr(R,'codex_thread_metadata',lambda home, targets=None:metadata)
 monkeypatch.setattr(R,'endpoint_path',lambda seed,endpoint_dir=None:str(tmp_path/(seed+'.sock')))
 async def forbidden(*a,**kw) -> None:pytest.fail('No native adapter/fallback may run for excluded child')
 live=os.getpid()
 peers=[{'name':'root-face','vendor':'codex','target':ROOT,'codexPid':live},{'name':'child-face','vendor':'codex','target':CHILD,'aliases':['child-readable'],'codexPid':live},{'name':'unknown-face','vendor':'codex','target':UNKNOWN,'codexPid':live},{'name':'agy-face','vendor':'agy','target':'agy-target'}]
 obj=R.Router(peers,sessions_dir=tmp_path,state_dir=tmp_path,endpoint_dir=tmp_path,adapters={'codex':forbidden,'agy':forbidden},codex_locks_dir=tmp_path/'locks')
 return obj,metadata

def test_fixed_peer_configuration_cannot_bypass_root_eligibility(router) -> None:
 obj,metadata=router
 assert set(obj.peers)=={'root-face','agy-face'}
 assert obj.pick_peer(ROOT)=='root-face' and obj.peers['root-face']['target']==ROOT
 for alias in [CHILD,'codex-'+CHILD,'child-face','child-readable',UNKNOWN,'unknown-face']:
  with pytest.raises(ValueError,match='independently sendable root'):obj.pick_peer(alias)

@pytest.mark.parametrize('alias',['child-face','child-readable'])
def test_fixed_child_send_refuses_without_parent_retarget_or_fallback(router,alias,monkeypatch: pytest.MonkeyPatch) -> None:
 obj,_=router
 async def forbidden(*a,**kw) -> None:pytest.fail('Excluded child must not reach transport fallback')
 monkeypatch.setattr(obj,'_transport_send_to_session',forbidden)
 got=asyncio.run(obj._dispatch({'op':'send','to':alias,'text':'substantive nonce payload'}))
 assert got['ok'] is False and 'independently sendable root' in got['error']

@pytest.mark.parametrize('alias',[CHILD,'codex-'+CHILD])
def test_child_thread_id_send_retargets_to_sendable_root_parent_only(router,alias,monkeypatch: pytest.MonkeyPatch) -> None:
 obj,_=router;seen=[]
 async def root_adapter(peer,text) -> str:seen.append((peer['target'],text));return 'ok'
 obj.adapters['codex']=root_adapter
 async def forbidden(*a,**kw) -> None:pytest.fail('Child thread id must not reach transport fallback')
 monkeypatch.setattr(obj,'_transport_send_to_session',forbidden)
 asyncio.run(obj._dispatch({'op':'send','to':alias,'text':'substantive nonce payload'}))
 assert [t for t,_ in seen]==[ROOT]

def test_turn_rechecks_per_uuid_source_before_native_adapter(router) -> None:
 obj,metadata=router;metadata[ROOT]={'source':CHILD_SOURCE,'thread_source':'subagent'}
 assert obj.peer_readiness()['root-face'] is False
 assert 'not an independently sendable root' in asyncio.run(obj.turn('root-face','message'))

_REAL_CONTRACT=R._contract

class _over(SimpleNamespace):
 """A fake contract whose unset attributes fall through to the real protocol module."""
 def __getattr__(self,name):
  return getattr(_REAL_CONTRACT(),name)

def test_lock_discovery_applies_same_positive_root_classifier(tmp_path: Path,monkeypatch: pytest.MonkeyPatch) -> None:
 locks=tmp_path/'locks';locks.mkdir();metadata=rows(tmp_path)
 for sid in [ROOT,CHILD,UNKNOWN]:(locks/(sid+'.lock')).write_text('inert lock fixture')
 monkeypatch.setattr(R,'codex_thread_metadata',lambda home, targets=None:metadata);monkeypatch.setattr(R,'lock_held',lambda path:True)
 monkeypatch.setattr(R,'_contract',lambda:SimpleNamespace(read_codex_address=lambda home,ident,box:{'address_version':1,'name':'repo-codex-box-1','box':box},safe_alias=lambda a:True,local_box=lambda:'fixture-box',box_id=lambda b:b))
 monkeypatch.setattr(R,'_roster',lambda:SimpleNamespace(delivery_settings_home=lambda:tmp_path))
 rollout=tmp_path/'sessions'/('rollout-2026-01-01T00-00-00-'+ROOT+'.jsonl');rollout.parent.mkdir()
 rollout.write_text(json.dumps({'type':'session_meta','payload':{'source':'vscode'}})+'\n')
 got=R.load_lock_peers(locks,'codex')
 assert len(got)==1 and got[0]['target']==ROOT
 assert all(row['target']!=CHILD for row in got)

def test_existing_non_codex_peer_with_uuid_target_is_unchanged(tmp_path: Path,monkeypatch: pytest.MonkeyPatch) -> None:
 monkeypatch.setattr(R,'endpoint_path',lambda *a:str(tmp_path/'control'))
 obj=R.Router([{'name':'agy-root','vendor':'agy','target':CHILD}],sessions_dir=tmp_path,state_dir=tmp_path,adapters={'agy':object()})
 assert obj.pick_peer(CHILD)=='agy-root'

@pytest.fixture
def fallback_roster(router,tmp_path: Path,monkeypatch: pytest.MonkeyPatch):
 obj,metadata=router
 # Canonical roster functions are mocked only at the process/field boundary;
 # source eligibility still uses the actual classifier and observed metadata.
 roster=R._roster()
 monkeypatch.setattr(roster,'session_identity',lambda e:{'vendor':e.get('vendor','unknown')})
 monkeypatch.setattr(roster,'pid_alive',lambda pid:pid in (700,701))
 monkeypatch.setattr(roster,'listed_row',lambda d,rows=():d.get('pid') in (700,701))
 monkeypatch.setattr(roster,'proc_start',lambda pid:'birth-'+str(pid))
 monkeypatch.setattr(roster,'pid_domain',lambda:'test-domain')
 monkeypatch.setattr(R,'_contract',lambda:_over(
  mirror_addresses=lambda e:[e.get('name'),e.get('unimatrixFarName')],
  projected_addresses=lambda e:e.get('aliases',[]),
  build_frame=lambda *a,**k:{'msg_id':'fixture-msg'},stamp=lambda f,*a,**k:f,
  local_box=lambda:'fixture-box',box_id=lambda b:'fixture-box' if b==R.socket.gethostname() else b,agent_row=lambda e,box:{'name':e.get('name'),'box':box}))
 def put(name,**extra):
  row={'name':name,'vendor':'codex','pid':700,'procStart':'birth-700','pidDomain':'test-domain','messagingSocketPath':'fixture-local-endpoint',**extra}
  (tmp_path/(str(len(list(tmp_path.glob('*.json'))))+'.json')).write_text(json.dumps(row))
  return row
 return obj,metadata,put

def test_remote_legacy_codex_uuid_uses_verified_bridge_not_local_metadata(fallback_roster,monkeypatch: pytest.MonkeyPatch) -> None:
 obj,metadata,put=fallback_roster;remote_sid='22222222-2222-4222-8222-222222222222';address='codex-'+remote_sid
 put('readable-remote-face',unimatrixFarName=address,unimatrixRemote='mac-mini-lan',macSocketPath='uds:/tmp/remote-face.sock',farPid=812,box='mac-mini',messagingSocketPath='fixture-bridge-endpoint')
 assert remote_sid not in metadata and obj.pick_peer(address) is None
 assert obj.resolve_sender(address)=='fixture-bridge-endpoint'
 observed=[]
 async def face(*a) -> str:return 'transport-fixture'
 async def deliver(peer,ep,frame) -> None:observed.append(ep)
 monkeypatch.setattr(obj,'_transport_face',face);monkeypatch.setattr(obj,'_deliver_as_peer',deliver)
 reply=asyncio.run(obj._dispatch({'op':'send','to':address,'text':'real payload nonce'}))
 assert reply['ok'] and observed==['fixture-bridge-endpoint']

@pytest.mark.parametrize('address',['child-custom-owned',CHILD,'codex-'+CHILD])
def test_discovered_child_custom_owned_alias_fails_at_resolved_identity_boundary(fallback_roster,address) -> None:
 obj,metadata,put=fallback_roster;obj.refused_codex_addresses.clear()
 put('stale-child-face',target=CHILD,session_id=CHILD,aliases=['child-custom-owned',CHILD,'codex-'+CHILD])
 assert obj.pick_peer(address) is None
 assert obj.resolve_sender(address,'unsafe-fallback')==''

def test_local_codex_missing_metadata_fails_closed_without_name_or_pid_sid_inference(fallback_roster) -> None:
 obj,metadata,put=fallback_roster
 put('unknown-local',target=UNKNOWN)
 assert obj.resolve_sender('unknown-local','unsafe-fallback')==''

def test_local_codex_face_with_only_uuid_name_never_infers_native_target(fallback_roster) -> None:
 obj,metadata,put=fallback_roster
 put('codex-'+ROOT,sessionId='peer-codex-face-700')
 assert obj.resolve_sender('codex-'+ROOT,'unsafe-fallback')==''

@pytest.mark.parametrize('change',['missing_far_socket','missing_box','same_box','dead_generation','wrong_domain'])
def test_unverified_remote_fields_cannot_bypass_local_source_gate(fallback_roster,change) -> None:
 obj,metadata,put=fallback_roster
 fields={'unimatrixRemote':'mac-mini-lan','macSocketPath':'uds:/tmp/far.sock','farPid':812,'box':'mac-mini'}
 if change=='missing_far_socket':del fields['macSocketPath']
 elif change=='missing_box':del fields['box']
 elif change=='same_box':fields['box']=R.socket.gethostname()
 elif change=='dead_generation':fields['procStart']='old-birth'
 else:fields['pidDomain']='foreign-domain'
 put('unverified-remote',**fields)
 assert obj.resolve_sender('unverified-remote','unsafe-fallback')==''

def test_ineligible_local_identity_never_retargets_to_same_named_remote(fallback_roster) -> None:
 obj,metadata,put=fallback_roster
 put('shared-address',target=CHILD)
 put('shared-address',unimatrixRemote='mac-mini-lan',macSocketPath='uds:/tmp/far.sock',farPid=812,box='mac-mini')
 assert obj.resolve_sender('shared-address')==''

def test_local_root_and_non_codex_resolved_sessions_are_preserved(fallback_roster) -> None:
 obj,metadata,put=fallback_roster
 put('external-root',target=ROOT);put('external-agy',vendor='agy',target=CHILD)
 assert obj.resolve_sender('external-root')=='fixture-local-endpoint'
 assert obj.resolve_sender('external-agy')=='fixture-local-endpoint'

@pytest.fixture
def registration_api(tmp_path: Path,monkeypatch: pytest.MonkeyPatch) -> Path:
 monkeypatch.setattr(R,'_roster',lambda:SimpleNamespace(key_name=lambda pid,ep:str(pid)+'.key',proc_start=lambda pid:'birth-'+str(pid),pid_domain=lambda:'test-domain'))
 return tmp_path

def test_legacy_root_face_publishes_explicit_accepted_native_target(registration_api) -> None:
 name='codex-agent-klabauter-d3cfb00b01-on-machine-a'
 peer={'name':name,'vendor':'codex','target':ROOT}
 face=R.Registration(name,'fixture-pipe',str(registration_api),vendor='codex',peer=peer)
 assert face.data['target']==ROOT
 assert face.data['sessionId'].startswith('peer-') and face.data['sessionId']!=ROOT
 assert face.data['name']==name and face.data['nameSource']=='derived'
 assert 'address_version' not in face.data and 'role' not in face.data and 'session_id' not in face.data

@pytest.mark.parametrize('peer',[None,{}, {'name':'face','vendor':'codex'},{'name':'face','vendor':'codex','target':'not-a-uuid'},{'name':'face','vendor':'codex','target':ROOT,'session_id':CHILD},{'name':'other-name','vendor':'codex','target':ROOT},{'name':'face','vendor':'agy','target':ROOT}])
def test_codex_face_without_accepted_native_target_refuses_before_roster_write(registration_api,peer) -> None:
 with pytest.raises(ValueError,match='accepted peer native target'):R.Registration('face','fixture-pipe',str(registration_api),vendor='codex',peer=peer)
 assert list(registration_api.iterdir())==[]

def test_old_legitimate_local_root_face_without_native_binding_is_not_guessed(fallback_roster) -> None:
 obj,metadata,put=fallback_roster
 name='codex-agent-klabauter-d3cfb00b01-on-machine-a'
 put(name,sessionId='peer-'+name+'-3940')
 assert obj.resolve_sender(name,'unsafe-fallback')==''

def test_new_legacy_face_explicit_target_restores_same_name_root_route(fallback_roster) -> None:
 obj,metadata,put=fallback_roster
 name='codex-agent-klabauter-d3cfb00b01-on-machine-a'
 put(name,sessionId='peer-'+name+'-3940',target=ROOT)
 assert obj.resolve_sender(name)=='fixture-local-endpoint'

def test_known_child_inbound_refuses_once_before_background_task_or_adapter(router,monkeypatch: pytest.MonkeyPatch) -> None:
 obj,metadata=router;metadata[ROOT]={'source':CHILD_SOURCE,'thread_source':'subagent'}
 def forbidden(*a,**kw) -> None:pytest.fail('Known child must refuse before scheduling any background task')
 monkeypatch.setattr(R.asyncio,'create_task',forbidden)
 before=set(obj.tasks)
 result=asyncio.run(obj._dispatch({'op':'inbound','peer':'root-face','frame':{'content':'substantive nonce'}}))
 assert result=={'ok':False,'error':'Codex target is not an independently sendable root'}
 assert obj.tasks==before


def test_named_turn_and_child_resolution_only_query_the_relevant_threads(router, monkeypatch):
    obj, metadata = router
    queried = []

    def select(home, targets):
        queried.append(list(targets))
        return {target: metadata[target] for target in targets}

    async def accept(peer, text):
        return "delivered"

    monkeypatch.setattr(R, "codex_thread_metadata", select)
    obj.adapters["codex"] = accept
    assert asyncio.run(obj.turn("root-face", "test message")) == "delivered"
    assert queried == [[ROOT]]
    queried.clear()
    assert obj.codex_subagent_root(CHILD) == ROOT
    assert queried == [[CHILD], [ROOT]]
