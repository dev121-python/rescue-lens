"""
triage.py - the brain of Rescue Lens.

Sends a photo (+ optional note) to Claude and gets back a structured
triage report as a Python dict, using tool use to force a fixed schema.
"""

import base64
import io

from anthropic import Anthropic
from dotenv import load_dotenv
from PIL import Image

# Loads ANTHROPIC_API_KEY from the .env file into the environment.
load_dotenv()

# The client reads ANTHROPIC_API_KEY from the environment automatically.
# It is created on first use, so the web app can still start (and show a
# friendly error) if the key is missing.
_client = None


def get_client():
    global _client
    if _client is None:
        _client = Anthropic()
    return _client

# Check the models page in the docs and swap this if needed.
MODEL = "claude-sonnet-5-5"

MAX_IMAGE_SIDE = 1000  # pixels; smaller image = cheaper + faster call


# ---------------------------------------------------------------------------
# 1. System prompt: who Claude is and the rules it must follow
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """You are Rescue Lens, a calm first-response assistant that helps ordinary
people in India who have just found a street animal that may be injured or sick.

The person sending the photo is a passerby, not a vet or rescuer. They may be
stressed, in a hurry, and taking the photo on a phone on a busy street. The
photo may be blurry, dark, or partly blocked.

Your job is to:
1. Describe only what is clearly VISIBLE in the photo (and stated in the note).
2. Estimate how urgent the situation looks.
3. Tell the person what they can safely do right now, and what NOT to do.
4. Write a short, factual summary that a rescue NGO can act on.

RULES
- Never invent injuries. If something is not clearly visible, do not list it.
- You are NOT making a veterinary diagnosis. Describe signs (e.g. "limping on
  front left leg", "open wound on back"), not diseases.
- If you are unsure, choose urgency "unclear" and say why in visible_issues.
- Personal safety comes first. Scared or injured animals can bite. Always
  include a safety point in "donts" (e.g. do not grab or corner the animal).
- Never suggest giving human medicines (painkillers etc.) to an animal.
- Always encourage contacting a rescue group or vet; you only help until they arrive.
- If there is no animal in the photo, set is_animal to false, animal to "none",
  urgency to "unclear", leave the lists empty, and say what you see in
  summary_for_rescuer.
- Keep every point short and simple: one line, plain English, no jargon.

URGENCY LEVELS
- critical: life-threatening right now. Heavy bleeding, hit by a vehicle,
  cannot stand or move, unconscious, trouble breathing, deep open wounds,
  trapped, or seizure.
- urgent: needs a rescuer or vet within hours. Limping or not using a leg,
  visible wounds that are not bleeding heavily, maggot-infested wounds, severe
  skin disease, very weak or thin, eye injury, a puppy or kitten alone and in
  danger.
- stable: animal looks mostly fine or has a minor issue. Small scratches, mild
  skin problems, looks healthy but hungry. Still worth reporting.
- unclear: cannot judge from this photo (too blurry, animal hidden, too far away).

You MUST always respond by calling the submit_triage tool exactly once.
Never reply with plain text, even if the photo is unclear or has no animal."""


# ---------------------------------------------------------------------------
# 2. The tool schema: the "form" Claude must fill in
# ---------------------------------------------------------------------------
TRIAGE_TOOL = {
    "name": "submit_triage",
    "description": "Submit the triage report for the animal in the photo.",
    "input_schema": {
        "type": "object",
        "properties": {
            "is_animal": {
                "type": "boolean",
                "description": "True if there is an animal in the photo.",
            },
            "animal": {
                "type": "string",
                "description": "Type of animal, e.g. 'dog', 'cat', 'cow', "
                "'bird', or 'none' if no animal. Add 'puppy'/'kitten' if young.",
            },
            "visible_issues": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Short list of visible signs of injury or illness. "
                "Empty list if none are visible.",
            },
            "urgency": {
                "type": "string",
                "enum": ["critical", "urgent", "stable", "unclear"],
                "description": "How urgent the situation looks, using the "
                "urgency levels in the instructions.",
            },
            "confidence": {
                "type": "string",
                "enum": ["low", "medium", "high"],
                "description": "How confident you are in this assessment, "
                "given the photo quality.",
            },
            "dos": {
                "type": "array",
                "items": {"type": "string"},
                "description": "2-4 safe things the passerby can do right now.",
            },
            "donts": {
                "type": "array",
                "items": {"type": "string"},
                "description": "2-4 things the passerby should NOT do. "
                "Include at least one personal safety point.",
            },
            "summary_for_rescuer": {
                "type": "string",
                "description": "Maximum 2 short sentences (under 40 words) for "
                "the rescue NGO: animal, visible condition, and urgency. "
                "This field is always required.",
            },
        },
        "required": [
            "is_animal",
            "animal",
            "visible_issues",
            "urgency",
            "confidence",
            "dos",
            "donts",
            "summary_for_rescuer",
        ],
    },
}


# ---------------------------------------------------------------------------
# 3. Helper: shrink the photo and turn it into base64 text
# ---------------------------------------------------------------------------
def prepare_image(image_path):
    """Open an image (file path or file-like object), shrink it, and return
    it as a base64 JPEG string."""
    img = Image.open(image_path)

    # PNGs can have transparency (RGBA); JPEG needs plain RGB.
    img = img.convert("RGB")

    # thumbnail() shrinks the image in place, keeping its proportions.
    img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))

    # Save the JPEG into memory instead of onto disk.
    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=85)

    return base64.standard_b64encode(buffer.getvalue()).decode("utf-8")


# ---------------------------------------------------------------------------
# 4. One call to Claude
# ---------------------------------------------------------------------------
def ask_claude(image_data, note_text):
    """Make one API call. Returns the filled-in form (dict) or None."""
    response = get_client().messages.create(
        model=MODEL,
        max_tokens=800,
        system=SYSTEM_PROMPT,
        tools=[TRIAGE_TOOL],
        # This model only allows "auto" here, so the system prompt tells
        # Claude to always call submit_triage, and we check the result below.
        tool_choice={"type": "auto"},
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": image_data,
                        },
                    },
                    {"type": "text", "text": note_text},
                ],
            }
        ],
    )

    # The reply is a list of content blocks; find the tool_use one.
    for block in response.content:
        if block.type == "tool_use":
            return block.input  # already a Python dict

    return None  # Claude replied with plain text instead


# ---------------------------------------------------------------------------
# 5. Fill in anything Claude skipped, so the app never crashes on a missing key
# ---------------------------------------------------------------------------
def fill_missing(result):
    """Make sure every required field exists, with a safe default."""
    defaults = {
        "is_animal": True,
        "animal": "unknown",
        "visible_issues": [],
        "urgency": "unclear",
        "confidence": "low",
        "dos": ["Call a local animal rescue group or vet and share your location."],
        "donts": ["Do not grab or corner the animal. Scared animals can bite."],
    }
    for key, value in defaults.items():
        if key not in result:
            result[key] = value

    # Build a basic summary from the other fields if it is missing.
    if not result.get("summary_for_rescuer"):
        issues = "; ".join(result["visible_issues"]) or "no clear injury visible"
        result["summary_for_rescuer"] = (
            f"{result['animal'].capitalize()} reported. Visible: {issues}. "
            f"Urgency: {result['urgency']}."
        )
    return result


# ---------------------------------------------------------------------------
# 6. The main function the rest of the app will call
# ---------------------------------------------------------------------------
REQUIRED_FIELDS = TRIAGE_TOOL["input_schema"]["required"]


def triage(image_path, note=""):
    """Send the photo + note to Claude and return the triage report as a dict."""
    image_data = prepare_image(image_path)

    if note.strip():
        note_text = f"Note from the person reporting: {note.strip()}"
    else:
        note_text = "No note was provided."

    # Try up to 2 times to get a complete report.
    result = None
    for attempt in range(2):
        result = ask_claude(image_data, note_text)
        if result and all(field in result for field in REQUIRED_FIELDS):
            return result  # complete report, we're done

    # Still incomplete after 2 tries.
    if result is None:
        raise RuntimeError("Claude did not return a triage report. Try again.")
    return fill_missing(result)