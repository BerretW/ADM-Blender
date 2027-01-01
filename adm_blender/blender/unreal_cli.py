"""Headless Unreal FBX -> ADM batch conversion (``blender --command adm_unreal_convert``)."""

import argparse
import json
import sys

import bpy

from . import unreal_intake as intake


def parser():
    p = argparse.ArgumentParser(prog="adm_unreal_convert", description="Convert Unreal FBX assets to ADM.")
    p.add_argument("--input", "-i", action="append", required=True, help="model file or directory (repeatable)")
    p.add_argument("--output", "-o", required=True, help="output directory (source files are never modified)")
    p.add_argument("--formats", choices=("fbx", "all"), default="fbx",
                   help="formats read from directories: only FBX (default) or also glTF, USD, OBJ, PLY and STL")
    p.add_argument("--config", help="JSON file with settings and per-asset overrides")
    p.add_argument("--texture-dir", action="append", dest="texture_dirs", help="extra texture directory")
    p.add_argument("--pose", choices=("keep", "tpose"), help="keep the bind pose or convert A-pose to T")
    p.add_argument("--facing", choices=("auto", "keep", "rotate_180"))
    p.add_argument("--scale", type=float, help="extra size factor (default: fix obvious unit mistakes)")
    p.add_argument("--profile", choices=("auto", "generic"))
    p.add_argument("--normal-convention", choices=("auto", "directx", "opengl"))
    p.add_argument("--root-motion", choices=("auto", "extract", "in_place", "ignore"))
    p.add_argument("--binding", choices=("auto", "exact", "semantic", "both"))
    p.add_argument("--image-format", choices=("preserve", "png", "auto", "ktx2", "dds"))
    p.add_argument("--no-animations", action="store_true")
    p.add_argument("--strict-textures", action="store_true",
                   help="fail assets with missing or ambiguous textures")
    p.add_argument("--no-overwrite", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="convert and validate without writing ADM files")
    return p


def load_settings(args):
    data = {}
    if args.config:
        with open(args.config, encoding="utf-8") as fh:
            data = json.load(fh)
    for key in ("texture_dirs", "pose", "facing", "scale", "profile", "normal_convention", "root_motion", "binding",
                "image_format"):
        value = getattr(args, key)
        if value is not None:
            data[key] = value
    if args.no_animations:
        data["animations"] = False
    if args.strict_textures:
        data["strict_textures"] = True
    if args.no_overwrite:
        data["overwrite"] = False
    return intake.Settings(data)


def main(argv):
    """Returns 0 on success, 1 when any asset failed, 2 on invalid arguments."""
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    for obj in list(bpy.data.objects):  # factory startup scene
        bpy.data.objects.remove(obj)
    try:
        settings = load_settings(args)
        report = intake.run_batch(bpy.context, args.input, args.output, settings, write=not args.dry_run,
                                  formats=("FBX",) if args.formats == "fbx" else None,
                                  progress=lambda i, n, text: print(f"[{i + 1}/{n}] {text}", flush=True))
    except (intake.IntakeError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for asset in report["assets"]:
        print(f"{asset['status']:8} {asset['source']}")
        for message in asset["errors"]:
            print(f"         error: {message}")
    for item in report["unassigned_animations"]:
        print(f"UNASSIGNED {item['source']}: {item['reason']}")
    print(f"summary: {report['summary']}")
    return 1 if intake.report_failed(report) else 0
