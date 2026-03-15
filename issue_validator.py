"""
Civic Reporter Validation Module

This module provides validation utilities for the civic reporter application,
designed to work seamlessly with app.py's existing Flask structure.

Usage in app.py:

    from issue_validator import CivicValidator

    validator = CivicValidator()

    # In report_issue endpoint:
    img_valid, img_msg = validator.validate_image_file(image_file)
    caption = validator.get_florence_caption(image_path)
    score3 = validator.get_civic_score_strict3(caption, description)
"""

import os
import re
import traceback
import yaml
from PIL import Image


class CivicValidator:
    """
    Lightweight validation utility for civic reporter Flask app.

    Provides image validation, captioning, and strict score string output.
    """

    def __init__(self, groq_api_key=None):
        # API key: explicit arg > GROQ_API_KEY env var
        self.groq_api_key = groq_api_key or os.environ.get("GROQ_API_KEY", "")
        # Model: always read from config.yaml
        self.groq_model = self._load_model_from_config()
        self.ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
        self.florence_client = self._init_florence_client()

        # --- Startup diagnostics ---
        print(f"🔧 CivicValidator init:")
        print(f"   groq_api_key present: {bool(self.groq_api_key)}")
        if self.groq_api_key:
            print(f"   groq_api_key preview: '{self.groq_api_key[:8]}...' (length={len(self.groq_api_key)})")
        else:
            print("   ⚠️  groq_api_key is EMPTY — scoring will fail!")
        print(f"   groq_model: {self.groq_model}")

    def _load_model_from_config(self):
        """Read groq.model from config.yaml, falling back to a safe default."""
        try:
            config_path = os.path.join(os.path.dirname(__file__), "config.yaml")
            with open(config_path, "r") as f:
                cfg = yaml.safe_load(f)
            model = cfg.get("groq", {}).get("model", "llama-3.3-70b-versatile")
            print(f"✅ Loaded model from config.yaml: {model}")
            return model
        except Exception as e:
            print(f"⚠️  CivicValidator: could not read config.yaml, using default model: {e}")
            return "llama-3.3-70b-versatile"

    def _init_florence_client(self):
        try:
            from gradio_client import Client
            client = Client("GF-John/Florence-2")
            print("✅ Florence-2 client initialized")
            return client
        except Exception as e:
            print(f"⚠️  Florence-2 not available: {e}")
            return None

    def allowed_file(self, filename):
        if not filename:
            return False
        return '.' in filename and filename.rsplit('.', 1)[1].lower() in self.ALLOWED_EXTENSIONS

    def validate_image_file_path(self, path):
        """Validate an image by its saved file path (used for temp files in /check_image)."""
        try:
            if not path or not os.path.exists(path):
                return False, "File not found"
            ext = path.rsplit('.', 1)[-1].lower() if '.' in path else ''
            if ext not in self.ALLOWED_EXTENSIONS:
                return False, "Invalid file type."
            img = Image.open(path)
            img.verify()
            img = Image.open(path)
            width, height = img.size
            return True, "Valid image"
        except Exception as e:
            return False, f"Invalid image file: {str(e)}"

    def validate_image_file(self, file):
        try:
            if not file:
                return False, "No file provided"
            if not self.allowed_file(file.filename):
                return False, "Invalid file type."
            file.seek(0)
            img = Image.open(file)
            img.verify()
            file.seek(0)
            img = Image.open(file)
            width, height = img.size
            file.seek(0)
            if width < 100 or height < 100:
                return False, "Image too small."
            if width > 4000 or height > 4000:
                return False, "Image too large."
            return True, "Valid image"
        except Exception as e:
            return False, f"Invalid image file: {str(e)}"

    def get_florence_caption(self, image_path):
        print(f"🔄 Generating caption for: {os.path.basename(image_path)}")
        if not self.florence_client:
            return "Caption generation unavailable"
        if not os.path.exists(image_path):
            return "Image file not found"
        try:
            from gradio_client import handle_file
            result = self.florence_client.predict(
                image=handle_file(image_path),
                task_prompt="Detailed Caption",
                text_input=None,
                model_id="microsoft/Florence-2-large",
                api_name="/process_image"
            )
            caption = self._extract_caption(result)
            print(f"✅ Caption generated: {caption[:80]}{'...' if len(caption) > 80 else ''}")
            return caption
        except Exception as e:
            print(f"💥 Caption generation error: {e}")
            traceback.print_exc()
            return f"Caption generation failed: {str(e)}"

    def _extract_caption(self, result):
        try:
            if isinstance(result, (list, tuple)) and len(result) >= 1:
                caption = str(result[0]) if result[0] else "No caption generated"
            else:
                caption = str(result) if result else "No caption generated"
            if caption.startswith('{') and caption.endswith('}'):
                import ast
                try:
                    caption_dict = ast.literal_eval(caption)
                    if isinstance(caption_dict, dict):
                        caption = list(caption_dict.values())[0]
                except Exception:
                    pass
            return caption
        except Exception:
            return "Caption extraction failed"

    def get_civic_score_strict3(self, caption, description):
        """
        Returns ONLY a strict 3-digit string score as required (e.g., '087') for direct API app integration.
        """

        # --- Guard: no API key ---
        if not self.groq_api_key:
            print("💥 Validator: GROQ_API_KEY is empty — cannot make API call. Returning 000.")
            return "000"

        # --- Guard: empty inputs ---
        if not caption or not caption.strip():
            print("⚠️  Validator: caption is empty")
            caption = "No caption available"
        if not description or not description.strip():
            print("⚠️  Validator: description is empty")
            description = "No description provided"

        prompt_text = f"""You are a lenient civic issue validator for an Indian municipal reporting system.
Rate the civic relevance of this report on a scale of 0-100. Be GENEROUS — give benefit of the doubt.

Civic issues include (but are not limited to):
- Road damage, potholes, broken pavements, construction debris
- Water logging, drainage blockage, open manholes, broken pipes
- Garbage dumps, overflowing bins, littered streets
- Street light failure, electrical wire issues
- Broken walls, boundary damage, public property damage
- Sanitation issues, public toilet problems
- Tree falls, overgrown vegetation blocking roads
- Any outdoor urban/street scene can be civic-relevant

IMAGE CAPTION: "{caption}"
USER DESCRIPTION: "{description}"

Scoring guide:
- Any outdoor/street/urban image with a civic complaint description: 55-85
- Clear civic issue visible in image: 75-95
- Indoor or clearly unrelated image with vague description: 20-45
- Completely unrelated (selfie, food, nature landscape): 10-30
- If caption or description mentions ANY civic issue: score at least 50
- When in doubt, score HIGHER rather than lower

Respond EXACTLY in this format with ONLY a zero-padded 3-digit integer and nothing else:
<number>

Example valid responses:
085
055
007

Where <number> is an integer from 0 to 100, zero-padded to 3 digits."""

        # ---- Groq API Request ----
        try:
            # FIX: Import check before use
            try:
                from groq import Groq
            except ImportError as ie:
                print(f"💥 Validator: 'groq' package is not installed: {ie}")
                print("   Run: pip install groq")
                return "000"

            print(f"🤖 Validator: calling Groq API...")
            print(f"   model        = {self.groq_model}")
            print(f"   key preview  = '{self.groq_api_key[:8]}...' (length={len(self.groq_api_key)})")
            print(f"   caption len  = {len(caption)}")
            print(f"   desc len     = {len(description)}")

            client = Groq(api_key=self.groq_api_key)

            response = client.chat.completions.create(
                model=self.groq_model,
                messages=[
                    {"role": "system", "content": "You are a helpful assistant. Respond with only a zero-padded 3-digit integer score between 000 and 100."},
                    {"role": "user", "content": prompt_text}
                ],
                temperature=0.1,
                top_p=1,
                stream=False
            )

            # FIX: safe access to response content
            if not response.choices or not response.choices[0].message:
                print("💥 Validator: Groq returned empty choices")
                return "000"

            text = response.choices[0].message.content
            print(f"✅ Validator: raw score response: {repr(text)}")

            # FIX: check for empty response text before writing/parsing
            if not text or not text.strip():
                print("💥 Validator: Groq returned empty content string")
                with open("validator_debug_score_response.txt", "w") as f:
                    f.write("EMPTY RESPONSE FROM GROQ\n")
                    f.write(f"model: {self.groq_model}\n")
                    f.write(f"finish_reason: {response.choices[0].finish_reason}\n")
                return "000"

            # Save debug response
            with open("validator_debug_score_response.txt", "w") as f:
                f.write(f"raw text: {repr(text)}\n")
                f.write(f"model: {self.groq_model}\n")
                f.write(f"finish_reason: {response.choices[0].finish_reason}\n")
                f.write(f"usage: {response.usage}\n")

            return self._strict3score(text)

        except ImportError:
            # Already handled above, but catch again just in case
            return "000"

        except Exception as e:
            print(f"💥 Validator: scoring error ({type(e).__name__}): {e}")
            traceback.print_exc()  # FIX: print full stack trace for diagnosis
            # Save error to debug file
            with open("validator_debug_score_response.txt", "w") as f:
                f.write(f"EXCEPTION: {type(e).__name__}: {e}\n")
                f.write(traceback.format_exc())
            return "000"

    def _strict3score(self, text):
        """
        Extracts the integer score from text and outputs exactly a 3-digit string (zero-padded).
        """
        lines = text.strip().split('\n')

        # First pass: look for a line explicitly mentioning 'score'
        for line in lines:
            if 'score' in line.lower():
                numbers = re.findall(r'\d+', line)
                if numbers:
                    val = max(0, min(100, int(numbers[0])))
                    result = f"{val:03d}"
                    print(f"✅ _strict3score (score-line match): {result}")
                    return result

        # Second pass: look for any line that is purely a number (ideal model output)
        for line in lines:
            stripped = line.strip()
            if re.fullmatch(r'\d{1,3}', stripped):
                val = max(0, min(100, int(stripped)))
                result = f"{val:03d}"
                print(f"✅ _strict3score (pure number line): {result}")
                return result

        # Third pass: extract first number found anywhere
        for line in lines:
            numbers = re.findall(r'\d+', line)
            if numbers:
                val = max(0, min(100, int(numbers[0])))
                result = f"{val:03d}"
                print(f"✅ _strict3score (fallback first number): {result}")
                return result

        # FIX: was returning "82" (not zero-padded) — now returns proper "000"
        print("⚠️  _strict3score: no number found in response, returning 000")
        return "000"


# -- Module-level quick usage help --

def create_validator(groq_api_key=None):
    """Create a CivicValidator instance."""
    return CivicValidator(groq_api_key=groq_api_key)


def validate_image(file):
    validator = CivicValidator()
    return validator.validate_image_file(file)


def generate_caption(image_path):
    validator = CivicValidator()
    return validator.get_florence_caption(image_path)


def score_strict3(caption, description, groq_api_key=None):
    validator = CivicValidator(groq_api_key=groq_api_key)
    return validator.get_civic_score_strict3(caption, description)