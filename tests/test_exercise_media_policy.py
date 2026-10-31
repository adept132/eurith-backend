from datetime import datetime, timezone
from scripts.validate_exercise_media import validate_media_release as _validate

def validate_media_release(*args, **kwargs):
    return _validate(*args, now=datetime(2026, 10, 31, tzinfo=timezone.utc), **kwargs)


def asset():
    return dict(asset_id="photo", source_url="https://example.org/original", creator="Creator", license_id="CC-BY-4.0", license_url="https://creativecommons.org/licenses/by/4.0/", checked_at="2026-10-31T00:00:00Z", evidence_path="evidence/photo.json", permitted_uses=["commercial", "offline", "self_host", "derivatives"], attribution="Creator / CC BY 4.0 / cropped", restrictions={"people": "reviewed", "brands": "reviewed", "rights_duration": "perpetual", "payment": "none"}, review_status="approved", visual_review="approved", source_version="sha256:exact-reviewed-version", frame="single photograph", asset_sha256="0"*64)


def binding(**changes):
    return dict(exercise_key="plank", asset_ids=["photo"], approximate=False, difference_note="", media_revision=1, **changes)


def test_license_and_active_search_gate():
    a=asset(); a["license_id"]="repository-MIT"
    assert any(i.code == "unverified_license" for i in validate_media_release([a],[binding()],[]))
    empty=binding(); empty["asset_ids"]=[]
    search=dict(exercise_key="plank", owner="researcher", status="searching", last_checked_at="2026-10-31T00:00:00Z", candidates=["source"], rejection_reasons=["wrong phase"], next_action="inspect original")
    assert any(issue.code == "inactive_media_search" for issue in validate_media_release([], [empty], [search]))
    search["process"]={"state":"running", "owner":"researcher", "checked_at":"2026-10-31T00:00:00Z", "evidence_path":"research/report.md", "last_action":"downloaded original", "handoff_to":"researcher"}
    assert validate_media_release([], [empty], [search]) == []


def test_approximation_requires_difference_note():
    row=binding(); row["approximate"]=True
    assert any(i.code == "missing_difference_note" for i in validate_media_release([asset()],[row],[]))
    row["difference_note"]="One implement rather than two."
    assert validate_media_release([asset()],[row],[]) == []


def test_single_static_frame_allowed():
    assert validate_media_release([asset()], [binding()], []) == []


def test_required_rights_and_precise_version():
    for field in ["source_version", "frame", "evidence_path", "creator", "attribution", "asset_sha256"]:
        a=asset(); a[field]=""
        assert validate_media_release([a], [binding()], [])
    a=asset(); a["permitted_uses"].remove("offline")
    assert any(i.code == "missing_permission" for i in validate_media_release([a],[binding()],[]))


def test_unknown_asset_and_derivative_do_not_pass():
    a=asset(); a["derivative_of"]="missing"
    assert validate_media_release([a], [binding()], [])
    assert validate_media_release([], [binding()], [])


def test_stale_search_is_not_active():
    row=binding(); row["asset_ids"]=[]
    search=dict(exercise_key="plank", owner="researcher", status="searching", last_checked_at="2020-01-01T00:00:00Z", candidates=["source"], rejection_reasons=[], next_action="inspect", process={"state":"running", "owner":"researcher", "checked_at":"2020-01-01T00:00:00Z", "evidence_path":"report.md", "last_action":"inspect", "handoff_to":"researcher"})
    assert any(i.code == "inactive_media_search" for i in validate_media_release([], [row], [search]))


def test_registered_catalog_never_falls_back_to_legacy_images():
    from api.services.exercise_media import technique_media
    from api.services.exercise_media import resolve_technique_media
    empty=binding();empty["asset_ids"]=[]
    assert resolve_technique_media("plank", {"licenses":[],"bindings":[empty]})["image_urls"] == []
    assert technique_media("not-p111") is None


def test_resolver_exposes_only_reviewed_binding_with_attribution():
    from api.services.exercise_media import resolve_technique_media
    a=asset(); a["media_path"]="licensed/photo.jpg"
    reg={"licenses":[a],"bindings":[binding()]}
    result=resolve_technique_media("plank",reg)
    assert result["image_urls"] == ["licensed/photo.jpg"]
    assert result["media_attribution"] == a["attribution"]
    reg["licenses"][0]["review_status"]="candidate"
    assert resolve_technique_media("plank",reg)["image_urls"] == []


def test_real_api_thumbnail_helper_blocks_legacy_for_registered_keys():
    # Execute the actual route helper without importing its DB/session dependency.
    import ast
    from pathlib import Path
    from types import SimpleNamespace
    from api.services.exercise_media import technique_media
    source=ast.parse(Path("api/routers/exercises.py").read_text(encoding="utf-8"))
    helper=next(n for n in source.body if isinstance(n,ast.FunctionDef) and n.name=="_thumb_url")
    from api.services.exercise_media import resolve_technique_media
    placeholder=dict(binding(), exercise_key="farmer_carry", asset_ids=[])
    lookup=lambda key: resolve_technique_media(key,{"licenses":[],"bindings":[placeholder]})
    ns={"Request":object,"Optional":__import__("typing").Optional,"technique_media":lookup}
    exec(compile(ast.Module(body=[helper],type_ignores=[]),"route-helper","exec"),ns)
    req=SimpleNamespace(base_url="https://app.example/")
    assert ns["_thumb_url"](req,["legacy.jpg"],True,"farmer_carry") == (None,False)
    assert ns["_thumb_url"](req,["legacy.jpg"],True,"old-other") == ("https://app.example/media/legacy.jpg",True)
    calls=[n for n in ast.walk(source) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=="_thumb_url"]
    assert len(calls)==4
    assert all(len(n.args)==4 for n in calls)  # list/search dict and ORM branches


def test_detail_schema_preserves_media_metadata():
    from api.schemas.exercises import ExerciseDetailResponse
    row=ExerciseDetailResponse(id=1,name="Plank",category="base",main_muscle_group="abs",secondary_muscle_groups=[],equipment_needed=[],difficulty="beginner",image_difference_note="Different phase",media_revision=2,media_attribution="Creator / CC BY")
    assert row.model_dump()["media_revision"]==2
    assert row.model_dump()["image_difference_note"]=="Different phase"


def test_legacy_apply_commands_stop_before_database_or_copy():
    import ast
    from pathlib import Path
    source=ast.parse(Path("scripts/ingest_exercise_images.py").read_text(encoding="utf-8"))
    commands=[n for n in source.body if isinstance(n,ast.AsyncFunctionDef) and n.name in ("cmd_apply","cmd_apply_propagation")]
    assert len(commands)==2
    for fn in commands:
        assert isinstance(fn.body[1],ast.Raise)
        assert len(fn.body)==2  # docstring and unconditional refusal only


def test_actual_list_search_detail_bodies_use_reviewed_registry_without_db():
    import ast
    import asyncio
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from api.schemas.exercises import ExerciseListItemResponse, ExerciseSearchItem, ExerciseDetailResponse
    from api.services.exercise_media import technique_media
    source=ast.parse(Path("api/routers/exercises.py").read_text(encoding="utf-8"))
    names={"_thumb_url","list_exercises","search_exercises","get_exercise_detail"}
    nodes=[n for n in source.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names]
    for n in nodes:
        n.decorator_list=[];n.returns=None;n.args.defaults=[]
        for arg in n.args.args: arg.annotation=None
    from api.services.exercise_media import resolve_technique_media
    placeholder=dict(binding(), exercise_key="farmer_carry", asset_ids=[])
    lookup=lambda key: resolve_technique_media(key,{"licenses":[],"bindings":[placeholder]})
    ns=dict(technique_media=lookup,ExerciseListItemResponse=ExerciseListItemResponse,ExerciseSearchItem=ExerciseSearchItem,ExerciseDetailResponse=ExerciseDetailResponse,select=MagicMock(),UserExerciseNote=MagicMock(),UserExercisePreference=MagicMock(),Exercise=MagicMock(),get_base_exercise_query=MagicMock())
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"real-exercise-routes","exec"),ns)
    request=SimpleNamespace(base_url="https://app.example/")
    user=SimpleNamespace(id=1)
    row=dict(id=1,catalog_key="farmer_carry",tracking_profile=None,name="Carry",category="base",main_muscle_group="abs",secondary_muscle_groups=[],difficulty="beginner",equipment_needed=[],fatigue_tier=2,source="system",image_urls=["unverified.jpg"],image_approx=True,description=None,video_url=None,action=None,vector=None,laterality=None)
    async def run():
        for value in (row,SimpleNamespace(**row)):
            ns["ExerciseSearchService"]=SimpleNamespace(search_exercises=AsyncMock(return_value=[value]))
            listed=await ns["list_exercises"](request,None,None,None,False,None,object(),user)
            searched=await ns["search_exercises"](request,None,None,None,None,False,object(),user)
            assert listed[0].image_url is None and searched[0].image_url is None
        session=SimpleNamespace(execute=AsyncMock(side_effect=[SimpleNamespace(scalar_one_or_none=lambda:SimpleNamespace(**row)),SimpleNamespace(scalar_one_or_none=lambda:None),SimpleNamespace(scalar_one_or_none=lambda:None)]))
        detail=await ns["get_exercise_detail"](1,request,session,user)
        assert detail.image_urls==[] and detail.image_approx is False
        assert detail.media_revision==1
    asyncio.run(run())


def test_cc_by_sa_3_requires_notice_and_localized_phase_note():
    a=asset();a.update(license_id="CC-BY-SA-3.0",license_url="https://creativecommons.org/licenses/by-sa/3.0/",media_path="licensed/photo.jpg")
    row=binding();row.update(approximate=True,difference_note="Lower lifted phase",difference_notes={"ru":"Нижняя фаза удержания","en":"Lower lifted phase"})
    a["share_alike_notice"]="Image remains CC BY-SA 3.0"
    assert validate_media_release([a],[row],[]) == []
    from api.services.exercise_media import resolve_technique_media
    assert resolve_technique_media("plank",{"licenses":[a],"bindings":[row]})["image_difference_notes"] == row["difference_notes"]
