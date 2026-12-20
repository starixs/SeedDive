"""Create the StarDive onboarding sculpture in an empty Blender 4.5 LTS scene.

blender --background --factory-startup --python scripts/design/seed_sculpture.py -- \
  --dest /tmp/StarDive.png --size 1200 --samples 64
"""

import argparse
import math
import sys
from pathlib import Path

import bpy
from mathutils import Vector

parser = argparse.ArgumentParser()
parser.add_argument("--dest", type=Path, required=True)
parser.add_argument("--size", type=int, default=1200)
parser.add_argument("--samples", type=int, default=64)
parser.add_argument("--angle", type=float, default=70)
parser.add_argument("--save", action="store_true")
args = parser.parse_args(sys.argv[sys.argv.index("--") + 1 :])
args.dest.parent.mkdir(parents=True, exist_ok=True)

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.samples = args.samples
scene.cycles.use_denoising = True
scene.cycles.max_bounces = 6
scene.cycles.transparent_max_bounces = 5
scene.render.threads_mode = "FIXED"
scene.render.threads = 6
scene.render.resolution_x = scene.render.resolution_y = args.size
scene.render.resolution_percentage = 100
scene.render.image_settings.file_format = "PNG"
scene.render.image_settings.color_mode = "RGBA"
scene.render.image_settings.color_depth = "8"
scene.render.film_transparent = True
# Blender writes File into a PNG text chunk even when the on-image stamp
# is disabled. Do not publish a source path or the export date.
scene.render.use_stamp = False
scene.render.use_stamp_filename = False
scene.render.use_stamp_date = False
scene.render.use_stamp_time = False
scene.render.use_stamp_render_time = False
scene.render.use_stamp_frame = False
scene.render.use_stamp_camera = False
scene.render.use_stamp_scene = False
scene.render.filepath = str(args.dest.resolve())
scene.view_settings.view_transform = "Standard"
scene.view_settings.look = "None"
scene.view_settings.exposure = -0.55
scene.world = bpy.data.worlds.new("Soft studio")
scene.world.use_nodes = True
scene.world.node_tree.nodes.get("Background").inputs[0].default_value = (0.56, 0.68, 1, 1)
scene.world.node_tree.nodes.get("Background").inputs[1].default_value = 0.38


def tint(code):
    c = [int(code[k : k + 2], 16) / 255.0 for k in (0, 2, 4)]
    return tuple(((x + 0.055) / 1.055) ** 2.4 if x > 0.04045 else x / 12.92 for x in c) + (1,)


def material(name, colors, metallic, roughness, glass):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    tree = m.node_tree
    shader = tree.nodes.get("Principled BSDF")
    shader.inputs["Metallic"].default_value = metallic
    shader.inputs["Roughness"].default_value = roughness
    shader.inputs["Coat Weight"].default_value = 0.45
    shader.inputs["Coat Roughness"].default_value = 0.12
    shader.inputs["IOR"].default_value = 1.49
    shader.inputs["Transmission Weight"].default_value = glass
    uv = tree.nodes.new("ShaderNodeTexCoord")
    xyz = tree.nodes.new("ShaderNodeSeparateXYZ")
    ramp = tree.nodes.new("ShaderNodeValToRGB")
    cc = ramp.color_ramp
    cc.interpolation = "EASE"
    cc.elements.remove(cc.elements[1])
    for idx, (t, hex_) in enumerate(colors):
        item = cc.elements[0] if idx == 0 else cc.elements.new(t)
        item.position = t
        item.color = tint(hex_)
    tree.links.new(uv.outputs["Generated"], xyz.inputs[0])
    tree.links.new(xyz.outputs["Y"], ramp.inputs[0])
    tree.links.new(ramp.outputs[0], shader.inputs["Base Color"])
    return m


def rotated(x, y, z):
    a = math.radians(args.angle)
    return Vector((x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a), z))


def surface(name, verts, faces, mat):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    scene.collection.objects.link(obj)
    obj.data.materials.append(mat)
    for polygon in mesh.polygons:
        polygon.use_smooth = True
    return obj


def petal(name, phase, mat):
    verts, faces = [], []
    count, sides = 216, 48
    for i in range(count + 1):
        t = i / count
        phi = math.radians(-50 + 210 * t) + phase
        envelope = max(0.001, math.sin(math.pi * t)) ** 0.53
        width = (0.38 + 0.132 * math.cos((t - 0.26) * math.pi)) * envelope
        depth = 0.126 * envelope
        radius = 1.135 + 0.105 * math.cos(t * math.pi)
        X = math.cos(phi)
        Y = math.sin(phi)
        x = radius * X
        y = radius * Y * 0.9
        z = 0.57 * math.cos(phi - phase) + 0.07 * Y
        twist = 0.12 + 2.19 * (t - 0.25)
        for j in range(sides):
            s = math.tau * j / sides

            def soften(v):
                return math.copysign(abs(v) ** 0.45, v)

            a = width * soften(math.cos(s))
            b = depth * soften(math.sin(s))
            h = math.cos(twist) * a + math.sin(twist) * b
            d = -math.sin(twist) * a + math.cos(twist) * b
            verts.append(rotated(x + X * h, y + Y * h, z + d))
            if i > 0:
                v = (i - 1) * sides + j
                nxt = (i - 1) * sides + (j + 1) % sides
                faces.append((v, v + sides, nxt + sides, nxt))
    faces.extend([tuple(range(sides)), tuple(range((count + 1) * sides - 1, count * sides - 1, -1))])
    return surface(name, verts, faces, mat)


top = material("Boreal blue", [(0, "1618B9"), (0.41, "064FFF"), (0.8, "10C3FA"), (1, "3CFFF7")], 0.26, 0.09, 0.52)
bottom = material("Ultramarine", [(0, "2811B9"), (0.29, "4E3BFF"), (0.65, "224BFF"), (1, "80F8FF")], 0.31, 0.11, 0.41)
core = material("Seed", [(0, "091B90"), (0.28, "142EF1"), (0.72, "287BFF"), (1, "52F5FF")], 0.22, 0.13, 0.25)
petal("Crown", 0, top)
petal("Dive", math.pi, bottom)
bpy.ops.mesh.primitive_uv_sphere_add(segments=112, ring_count=64, radius=0.41, location=(0, 0, 0.1))
orb = bpy.context.object
orb.name = "Focus"
orb.data.materials.append(core)
bpy.ops.object.shade_smooth()


def light(name, position, w, h, energy, shade):
    lamp = bpy.data.lights.new(name, "AREA")
    lamp.shape = "RECTANGLE"
    lamp.size = w
    lamp.size_y = h
    lamp.energy = energy
    lamp.color = tint(shade)[:3]
    obj = bpy.data.objects.new(name, lamp)
    scene.collection.objects.link(obj)
    obj.location = Vector(position)
    obj.rotation_euler = (-obj.location).to_track_quat("-Z", "Y").to_euler()


light("Skylight", (-3.8, 3.8, 5.4), 4.8, 1.7, 520, "EDF9FF")
light("Edge", (3.9, 1.1, 1.2), 0.68, 5.2, 395, "CEF5FF")
light("Rim", (-0.5, 3, -3.8), 5.3, 0.9, 430, "86E3FF")
light("Floor", (1, -4, -0.8), 3.6, 1, 225, "917AFF")
light("Strip", (-4, -2, 0.1), 0.38, 3.1, 265, "89E3FF")
c_data = bpy.data.cameras.new("Orthographic")
camera = bpy.data.objects.new("Orthographic", c_data)
scene.collection.objects.link(camera)
camera.location = (0, 0, 11)
c_data.type = "ORTHO"
c_data.ortho_scale = 3.72
scene.camera = camera
if args.save:
    scene.render.filepath = "//StarDive.png"
    bpy.ops.wm.save_as_mainfile(filepath=str(args.dest.with_suffix(".blend").resolve()), compress=True)
    scene.render.filepath = str(args.dest.resolve())
bpy.ops.render.render(write_still=True)
