"""
title: Upscale Image
author: Insecure Erasure
description: Upscale an image by its name or URL
version: 1.5
"""

import asyncio
import html
import json
import logging
import random as _random
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
import re
from pydantic import BaseModel, Field

from fastapi.responses import HTMLResponse

log = logging.getLogger(__name__)

# The SeedVR2 Video Upscaler node validates its seed input with a max of
# 2^32-1 (uint32). ComfyUI rejects the whole prompt with 400 Bad Request if
# the seed exceeds it, so cap both random and user seeds to this bound.
_SEEDVR2_SEED_MAX: int = 4294967295


# =============================================================================
# Workflow node resolver — finds nodes by _meta.title (must be unique)
# =============================================================================

def _resolve_node(workflow: dict, title: str) -> tuple[str, dict]:
    """
    Find a workflow node by its _meta.title.

    Returns (node_id, node_dict). Titles must be unique in the workflow.
    """
    for node_id, node in workflow.items():
        if node.get("_meta", {}).get("title") == title:
            return (node_id, node)
    raise KeyError(
        f"Node with title {title!r} not found in workflow. "
        "Available titles: "
        + ", ".join(
            n.get("_meta", {}).get("title", "(no title)")
            for n in workflow.values()
        )
    )


# =============================================================================
# Workflow loader — cache/tools/<tool_id>/filename.json
# =============================================================================

def _load_workflow(tool_id: str, filename: str) -> str:
    """
    Load the workflow JSON from the tool's cache directory.

    Resolves CACHE_DIR / 'tools' / <tool_id> / <filename>.
    Returns the raw JSON string, ready for json.loads() followed by
    _resolve_node().

    Raises RuntimeError if the tool_id is empty or the file is not found.
    """
    if not tool_id:
        raise RuntimeError(
            "No tool_id provided. The tool must run inside Open WebUI "
            "to resolve the workflow from cache."
        )

    from open_webui.config import CACHE_DIR

    workflow_path = CACHE_DIR / 'tools' / tool_id / filename

    if not workflow_path.exists():
        raise FileNotFoundError(
            f"Workflow file not found at {workflow_path}. "
            f"Copy {filename} from the tool's directory to that path."
        )

    log.info("Loading workflow from %s", workflow_path)
    return workflow_path.read_text(encoding='utf-8')

# =============================================================================
# Embed template loader — cache/tools/<tool_id>/<tool>.html
# =============================================================================

def _load_embed(tool_id: str, filename: str) -> str:
    """
    Load the embed HTML template from the tool's cache directory.

    Resolves CACHE_DIR / 'tools' / <tool_id> / <filename>. Returns the raw
    HTML string; the _build_* methods inject their values into it.

    Raises RuntimeError if the tool_id is empty or the file is not found.
    """
    if not tool_id:
        raise RuntimeError(
            "No tool_id provided. The tool must run inside Open WebUI "
            "to resolve the embed template from cache."
        )

    from open_webui.config import CACHE_DIR

    embed_path = CACHE_DIR / 'tools' / tool_id / filename

    if not embed_path.exists():
        raise FileNotFoundError(
            f"Embed template not found at {embed_path}. "
            f"Copy {filename} from the tool's directory to that path."
        )

    log.info("Loading embed template from %s", embed_path)
    return embed_path.read_text(encoding='utf-8')



def _comfyui_connection_target(
    image_config, capability: str = "image_generation"
) -> tuple[str, str]:
    """Resolve the ComfyUI base URL and API key from Open WebUI's image config.

    Open WebUI >= 0.12 dropped the flat COMFYUI_BASE_URL / COMFYUI_API_KEY
    settings: image backends now live as a list of connections
    (IMAGE_CONNECTIONS), each with type/url/key/config. Read the ComfyUI
    connection from there and keep the legacy attributes as a fallback for
    older releases.

    When several ComfyUI connections exist, the one that defines the workflow
    for the requested capability (image_generation / image_edit) wins.

    Returns (base_url, api_key). base_url is "" when no ComfyUI server is
    configured, so the caller can report it instead of calling a bogus URL.
    """
    # Open WebUI <= 0.11: flat settings on the image config namespace
    legacy_base_url = getattr(image_config, "COMFYUI_BASE_URL", "") or ""
    if legacy_base_url:
        legacy_api_key = getattr(image_config, "COMFYUI_API_KEY", "") or ""
        return legacy_base_url.rstrip("/"), legacy_api_key

    # Open WebUI >= 0.12: configured image connections
    workflow_key = "edit_workflow" if capability == "image_edit" else "workflow"
    connections = []
    for connection in getattr(image_config, "IMAGE_CONNECTIONS", None) or []:
        if isinstance(connection, dict):
            data = connection
        elif hasattr(connection, "model_dump"):
            data = connection.model_dump()
        else:
            continue
        if str(data.get("type") or "").lower() != "comfyui":
            continue
        if not data.get("url"):
            continue
        connections.append(data)

    for connection in connections:
        if (connection.get("config") or {}).get(workflow_key):
            return connection["url"].rstrip("/"), connection.get("key") or ""

    if connections:
        return connections[0]["url"].rstrip("/"), connections[0].get("key") or ""

    return "", ""


_COMFY_QUEUE_TIMEOUT = 60           # seconds


async def _comfyui_queue_prompt(
    client: httpx.AsyncClient, base_url: str, api_key: str, workflow: dict
) -> str:
    """Submit a workflow to ComfyUI and return the prompt_id."""
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "prompt": workflow,
        "client_id": str(uuid.uuid4()),
    }

    resp = await client.post(
        f"{base_url.rstrip('/')}/prompt",
        json=payload,
        headers=headers,
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    prompt_id = data.get("prompt_id")
    if not prompt_id:
        raise RuntimeError(f"ComfyUI did not return a prompt_id: {data}")
    return prompt_id


async def _comfyui_wait_for_output(
    client: httpx.AsyncClient, base_url: str, api_key: str, prompt_id: str
) -> dict:
    """Poll /history/{prompt_id} until the workflow completes."""
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    history_url = f"{base_url.rstrip('/')}/history/{prompt_id}"

    for _ in range(_COMFY_QUEUE_TIMEOUT):
        resp = await client.get(history_url, headers=headers, timeout=10)
        resp.raise_for_status()
        history = resp.json()

        if prompt_id in history and history[prompt_id].get("outputs"):
            return history[prompt_id]["outputs"]

        await asyncio.sleep(1.0)

    raise TimeoutError(
        f"ComfyUI did not finish within {_COMFY_QUEUE_TIMEOUT}s "
        f"(prompt_id={prompt_id})"
    )


async def _comfyui_interrupt(base_url: str, api_key: str) -> None:
    """Interrupt the currently running ComfyUI generation."""
    try:
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        async with httpx.AsyncClient() as client:
            await client.post(
                f"{base_url.rstrip('/')}/interrupt",
                headers=headers,
                timeout=5,
            )
    except Exception:
        log.warning("Failed to interrupt ComfyUI", exc_info=True)


def _extract_image_filename(outputs: dict, output_node_id: str) -> tuple[str, str]:
    """
    Extract the image filename and type from the workflow outputs.

    Returns (filename, type). type is "output" or "temp" depending on
    whether the node saved to disk or only kept the result in memory.
    """
    node_output = outputs.get(output_node_id, {})

    for key in ("images",):
        items = node_output.get(key, [])
        if items and isinstance(items, list) and len(items) > 0:
            filename = items[0].get("filename")
            img_type = items[0].get("type", "output")
            if filename:
                return (filename, img_type)

    raise RuntimeError(
        f"Could not find an image filename in output node {output_node_id}. "
        f"Available outputs: {json.dumps(node_output, indent=2)}"
    )


class Tools:
    """
    Upscale a previously generated image.

    Only call when the user explicitly asks to upscale
    an image. Pass an image filename or an URL.

    image: The filename previously generated from the smart_generate_image
        response, or a direct URL to an external image.
    """

    class Valves(BaseModel):
        """Admin-level configuration."""

        comfyui_image_base_url: str = Field(
            default="",
            description=(
                "Public base URL for image links (overrides the "
                "ComfyUI connection URL from Admin Panel > Settings > Images). "
                "Leave empty to use the configured ComfyUI connection."
            ),
        )

    class UserValves(BaseModel):
        """User-level configuration (overrides admin valve)."""

        seed: int = Field(
            default=-1,
            description="Seed. -1 = random, >=0 = fixed seed for reproducibility.",
        )
        comfyui_image_base_url: str = Field(
            default="",
            description=(
                "Public base URL for image links. "
                "Overrides the admin valve and the ComfyUI connection URL from Admin Panel > Settings > Images."
            ),
        )

    def __init__(self):
        self.valves = self.Valves()
        self.citation = False


    def _build_compare_slider(self, image_a: str, image_b: str, tool_id: str = "") -> str:
        """
        Build the before/after comparison slider embed.
        
        The markup lives in upscale_image.html (loaded from the tool's cache
        directory); sizing behavior is documented in the header comment of
        that file and in DESIGN.md §10.
        """
        a = html.escape(image_a, quote=True)
        b = html.escape(image_b, quote=True)
        template = _load_embed(tool_id, "upscale_image.html")
        return re.sub(
            r"\{(\w+)\}",
            lambda m: {"a": a, "b": b}[m.group(1)],
            template,
        )

    async def upscale(
        self,
        image: str,
        __request__=None,
        __user__=None,
        __event_emitter__=None,
        __chat_id__=None,
        __message_id__=None,
        __id__: str = "",
    ):
        """
        Upscale a previously generated image.

        Only call when the user explicitly asks to upscale
        an image. Pass an image filename or an URL.

        The upscaled image is displayed in the chat as a Rich UI embed
        (image viewer with zoom and download). The tool returns the image
        URL as context ({'image': <url>}); use it for chained tool calls
        or to refer to the upscaled image.

        :param image: The filename previously generated from the smart_generate_image response, or a direct URL to an external image.
        """
        if __request__ is None:
            log.error("upscale called without request context")
            return "Error: The tool could not be initialized."

        try:
            if __event_emitter__:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {
                            "description": "\U0001f52e Upscaling image...",
                            "done": False,
                            "hidden": False,
                        },
                    }
                )

            from open_webui.routers.images import get_image_config

            image_config = await get_image_config()

            # ComfyUI target, resolved across Open WebUI versions: the legacy
            # COMFYUI_* settings (<= 0.11) or the image connections (>= 0.12)
            comfy_base_url, comfy_api_key = _comfyui_connection_target(image_config)
            if not comfy_base_url:
                return (
                    "Error: No ComfyUI server is configured. Add a ComfyUI image "
                    "connection in Admin Panel > Settings > Images, or set the "
                    "comfyui_image_base_url valve."
                )

            # =================================================================
            # Resolve image base URL for the output link
            #   UserValves > AdminValves > ComfyUI connection
            # =================================================================
            user_valves = (__user__ or {}).get("valves", None)
            user_image_base_url = (
                user_valves.comfyui_image_base_url
                if user_valves and user_valves.comfyui_image_base_url
                else ""
            )
            resolved_image_base_url = (
                user_image_base_url
                or self.valves.comfyui_image_base_url
                or comfy_base_url
            )

            # =================================================================
            # Build the workflow: load from cache and parse
            # =================================================================
            raw_workflow = _load_workflow(__id__, "seedvr2_upscale.json")
            workflow = json.loads(raw_workflow)

            # Configure image source — auto-detect URL vs filename
            _, load_image = _resolve_node(workflow, "Load Image (URL/Path)")
            node_img = load_image["inputs"]
            parsed = urlparse(image)
            if parsed.scheme and parsed.netloc:
                node_img["source"] = "url"
                node_img["url"] = image
                node_img.pop("image", None)
                node_img.pop("Choose file to upload", None)
            else:
                node_img["source"] = "temp"
                node_img["image"] = image
                node_img["url"] = ""

            # Seed: UserValve. -1 = random, >=0 = fixed. Inject into the
            # SeedVR2 Video Upscaler node. The node only accepts seeds up to
            # 2^32-1; larger values make ComfyUI reject the prompt, so clamp.
            user_seed = int(user_valves.seed) if user_valves and user_valves.seed != -1 else -1
            seed_arg = (
                min(user_seed, _SEEDVR2_SEED_MAX)
                if user_seed >= 0
                else _random.randint(0, _SEEDVR2_SEED_MAX)
            )
            _, seedvr2_node = _resolve_node(workflow, "SeedVR2 Video Upscaler (v2.5.24)")
            seedvr2_node["inputs"]["seed"] = seed_arg

            log.info(
                "Dispatching upscale workflow to ComfyUI (%s) - %s=%s, seed=%d",
                comfy_base_url,
                "url" if parsed.scheme and parsed.netloc else "file",
                image,
                seed_arg,
            )

            # Resolve the preview node for output extraction
            preview_image_id, _ = _resolve_node(workflow, "Random Preview Image")

            # =================================================================
            # Execute workflow via ComfyUI API
            # =================================================================
            comfy_base = comfy_base_url
            api_key = comfy_api_key

            async with httpx.AsyncClient() as client:
                prompt_id = await _comfyui_queue_prompt(
                    client, comfy_base, api_key, workflow
                )

                log.info("Upscale workflow queued - prompt_id=%s", prompt_id)

                try:
                    outputs = await _comfyui_wait_for_output(
                        client, comfy_base, api_key, prompt_id
                    )
                except asyncio.CancelledError:
                    log.info("Upscale cancelled by user - interrupting ComfyUI")
                    await _comfyui_interrupt(comfy_base, api_key)
                    raise

            # =================================================================
            # Extract image filename and build URL
            # =================================================================
            upscaled_filename, image_type = _extract_image_filename(
                outputs, preview_image_id
            )

            base = resolved_image_base_url.rstrip("/")
            upscaled_url = (
                f"{base}/api/view?filename={upscaled_filename}&type={image_type}"
            )

            if __event_emitter__:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {
                            "description": "\u2705 Image upscaled.",
                            "done": True,
                            "hidden": False,
                        },
                    }
                )

            # Rich UI embed (see DESIGN.md): the LLM receives only the
            # actionable context ({'image': url}) and never sees the HTML.
            # The result is a before/after comparison slider (the same embed
            # as compare_images, DESIGN.md §10): the ORIGINAL image vs the
            # UPSCALED one, in the chat embed AND in the fullscreen overlay
            # (floating maximize button, bottom-right). Both images share the
            # same aspect ratio (SeedVR2 preserves it), so the slider's
            # single-box sizing fits both with object-fit:cover. The original
            # URL is the passthrough argument when it is a URL, or the
            # temp-file URL (type=temp — the same directory the Load Image
            # node reads from) when it is a filename from a previous
            # generation.
            if parsed.scheme and parsed.netloc:
                original_url = image
            else:
                original_url = (
                    f"{base}/api/view?filename={image}&type=temp"
                )

            slider = self._build_compare_slider(original_url, upscaled_url, tool_id=__id__)
            return HTMLResponse(
                content=slider, headers={"Content-Disposition": "inline"}
            ), {"image": upscaled_url}

        except asyncio.CancelledError:
            log.info("upscale cancelled by user")
            if __event_emitter__:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {
                            "description": "\u2753 Image upscaling cancelled.",
                            "done": True,
                            "hidden": False,
                        },
                    }
                )
            return (
                "The image upscaling was cancelled by the user. "
                "Do not retry. Acknowledge the cancellation and wait "
                "for their next request."
            )
        except Exception as e:
            log.exception("upscale failed: %s", e)
            return f"Error upscaling image: {e}"
