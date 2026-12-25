"""`uap_picture(source, out_png)`: a picture of a camera or render target that cannot hit the
RHIReadSurfaceData assert [17tm467jywx].

The CLI ships this function's SOURCE into the editor inside the `uap exec` wrapper, so it runs
there, not here: it must stay ONE self-contained function (its own imports, no module globals, no
nested defs -- a closure over an unreal wrapper is a reference cycle, 17tm467hjjq).
"""

from __future__ import annotations


def uap_picture(source, out_path, width=1280, height=720):
    """Save a PNG of `source` to `out_path` (absolute) and return the path.

    source: a TextureRenderTarget2D (copied with a draw, never read directly; size is its own),
            a camera or scene capture (actor or component), or a (location, rotation) pair.
    The only target ever read back is the RTF_RGBA8 one created here.
    """
    import os
    import sys

    import unreal

    out_path = os.path.abspath(out_path) if os.path.isabs(out_path) else None
    if not out_path or not out_path.lower().endswith(".png"):
        raise ValueError("uap_picture: out_path must be an absolute path ending in .png")
    if source is None:
        raise ValueError("uap_picture: source is None")
    pose = source if isinstance(source, (tuple, list)) else None
    from_target = isinstance(source, unreal.TextureRenderTarget2D)
    camera = None
    if pose is None and not from_target:
        if isinstance(source, (unreal.CameraComponent, unreal.SceneCaptureComponent2D)):
            camera = source
        elif isinstance(source, unreal.Actor):
            camera = (source.get_component_by_class(unreal.CameraComponent)
                      or source.get_component_by_class(unreal.SceneCaptureComponent2D))
        if camera is None:
            raise ValueError(f"uap_picture: {source.get_name()} has no camera or scene capture")

    # Which world: the source's own (PIE objects live under UEDPIE_ packages). A bare pose or a
    # transient target uses the PIE world when one runs, else the editor world.
    subsystem = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    play = sys._getframe(1).f_globals.get("UAP_WORLD") or subsystem.get_game_world()
    in_pie = play is not None
    if camera is not None:
        in_pie = "UEDPIE_" in camera.get_path_name()
        if in_pie and play is None:
            raise RuntimeError("uap_picture: the camera is from a PIE world that is not running")
        if not in_pie and play is not None:
            raise RuntimeError("uap_picture: the camera is in the editor world while PIE runs; "
                               "pass the PIE camera, or stop PIE")
    world = play if in_pie else subsystem.get_editor_world()

    if from_target:
        width = source.get_editor_property("size_x")
        height = source.get_editor_property("size_y")
    target = unreal.RenderingLibrary.create_render_target2d(
        world, width, height, unreal.TextureRenderTargetFormat.RTF_RGBA8,
        unreal.LinearColor(0.0, 0.0, 0.0, 1.0))
    if target is None:
        raise RuntimeError("uap_picture: could not create a render target")
    actor = None
    try:
        if from_target:
            canvas, size, context = unreal.RenderingLibrary.begin_draw_canvas_to_render_target(
                world, target)
            canvas.draw_texture(source, unreal.Vector2D(0.0, 0.0), size, unreal.Vector2D(0.0, 0.0),
                                unreal.Vector2D(1.0, 1.0), unreal.LinearColor(1.0, 1.0, 1.0, 1.0),
                                unreal.BlendMode.BLEND_OPAQUE)
            unreal.RenderingLibrary.end_draw_canvas_to_render_target(world, context)
        else:
            if pose is not None:
                location, rotation = pose
                fov = 90.0
            else:
                location = camera.get_world_location()
                rotation = camera.get_world_rotation()
                fov = camera.get_editor_property(
                    "field_of_view" if isinstance(camera, unreal.CameraComponent) else "fov_angle")
            if in_pie:
                # Python cannot spawn into a PIE world; the cheat manager's `summon` can.
                before = [a.get_path_name() for a in unreal.GameplayStatics.get_all_actors_of_class(
                    world, unreal.SceneCapture2D)]
                unreal.SystemLibrary.execute_console_command(
                    world, "summon /Script/Engine.SceneCapture2D",
                    unreal.GameplayStatics.get_player_controller(world, 0))
                for found in unreal.GameplayStatics.get_all_actors_of_class(world, unreal.SceneCapture2D):
                    if found.get_path_name() not in before:
                        actor = found
                        break
                found = None
            else:
                actor = unreal.get_editor_subsystem(unreal.EditorActorSubsystem).spawn_actor_from_class(
                    unreal.SceneCapture2D, location, rotation, True)     # transient: never saved
            if actor is None:
                raise RuntimeError("uap_picture: could not spawn a capture actor (in PIE this needs "
                                   "a player controller with cheats: use the server / standalone)")
            actor.set_actor_location_and_rotation(location, rotation, False, False)
            capture = actor.get_component_by_class(unreal.SceneCaptureComponent2D)
            capture.set_editor_property("capture_every_frame", False)
            capture.set_editor_property("capture_on_movement", False)
            capture.set_editor_property("always_persist_rendering_state", True)
            capture.set_editor_property("fov_angle", fov)
            capture.set_editor_property("capture_source",
                                        unreal.SceneCaptureSource.SCS_FINAL_COLOR_LDR)
            if camera is not None:
                for name in ("post_process_settings", "post_process_blend_weight"):
                    capture.set_editor_property(name, camera.get_editor_property(name))
            capture.set_editor_property("texture_target", target)
            capture.capture_scene()
            capture.set_editor_property("texture_target", None)
        folder, name = os.path.split(out_path)
        os.makedirs(folder, exist_ok=True)
        if os.path.exists(out_path):
            os.remove(out_path)
        unreal.RenderingLibrary.export_render_target(world, target, folder, name)
    finally:
        if actor is not None:
            actor.destroy_actor()
        unreal.RenderingLibrary.release_render_target2d(target)
    if not os.path.isfile(out_path) or not os.path.getsize(out_path):
        raise RuntimeError("uap_picture: no file written at " + out_path)
    print("uap_picture: saved " + out_path)
    return out_path
