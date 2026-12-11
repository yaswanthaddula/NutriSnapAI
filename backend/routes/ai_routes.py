from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Any, Dict, List, Optional
import base64
import json
import os
import httpx

router = APIRouter(prefix="/ai", tags=["Offline AI Fallback"])

SCANNER_PROMPT = """
You are a professional food analyzer for a health app.
Analyze the image and return a strict JSON response.

CRITICAL RULES:
1. Extract ONLY the food name in "food_name" (e.g., "Hard Boiled Egg", "Apple"). DO NOT include quantities like "5" or "bowl" in the food name!
2. Extract the estimated quantity in "quantity" (number only, e.g., 5, 1.5, 100).
3. Extract the unit of measurement in "unit" (e.g., "pieces", "bowl", "plate", "grams", "ml", "packet").
4. "confidence" must be 0-100.
5. Provide "estimated_nutrition" for the given quantity as a fallback.

Format:
{
  "food_name": "string (food name only)",
  "quantity": number,
  "unit": "string",
  "confidence": number,
  "estimated_nutrition": {
    "calories": number,
    "protein": number,
    "carbs": number,
    "fat": number
  }
}
"""

GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]


def _get_unique_keys(*env_names: str) -> List[str]:
    keys: List[str] = []
    for name in env_names:
        val = os.getenv(name, "").strip()
        if val and len(val) > 10 and val not in keys:
            keys.append(val)
    return keys


class AnalyzeFoodRequest(BaseModel):
    image_base64: str


class ChatProxyRequest(BaseModel):
    contents: List[Dict[str, Any]]
    generationConfig: Optional[Dict[str, Any]] = None


async def _call_gemini_models(keys: List[str], body: Dict[str, Any], default_error: str) -> str:
    last_error = default_error
    async with httpx.AsyncClient(timeout=20.0) as client:
        for api_key in keys:
            for model_name in GEMINI_MODELS:
                try:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
                    resp = await client.post(url, json=body)
                    data = resp.json()
                    if resp.status_code == 200:
                        text = (
                            data.get("candidates", [{}])[0]
                            .get("content", {})
                            .get("parts", [{}])[0]
                            .get("text")
                        )
                        if text:
                            return text
                    else:
                        last_error = data.get("error", {}).get("message") or f"Status {resp.status_code}"
                except Exception as exc:
                    last_error = str(exc)

    raise HTTPException(status_code=502, detail=last_error)


@router.post("/analyze-food")
async def analyze_food_proxy(request: AnalyzeFoodRequest):
    keys = _get_unique_keys(
        "SCANNER_GEMINI_API_KEY",
        "SCANNER_GEMINI_API_KEY_ALT",
        "GEMINI_HEALTH_KEY",
        "GEMINI_GYM_KEY",
        "GEMINI_API_KEY",
    )
    if not keys:
        raise HTTPException(status_code=500, detail="Scanner Gemini API key is not configured on the server.")

    body = {
        "contents": [{
            "parts": [
                {"text": SCANNER_PROMPT},
                {"inline_data": {"mime_type": "image/jpeg", "data": request.image_base64}},
            ]
        }]
    }

    text_result = await _call_gemini_models(keys, body, "AI Scanner is currently busy. Please try again.")
    cleaned = text_result.strip()
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace != -1:
        cleaned = cleaned[first_brace:last_brace + 1]
    parsed = json.loads(cleaned)
    if not parsed.get("food_name"):
        raise HTTPException(status_code=502, detail="Could not detect food name from image.")

    return {
        "food_name": parsed.get("food_name") or "Unknown Food",
        "quantity": parsed.get("quantity"),
        "unit": parsed.get("unit"),
        "confidence": parsed.get("confidence", 0),
        "estimated_nutrition": parsed.get("estimated_nutrition"),
    }


@router.post("/chat")
async def chat_proxy(request: ChatProxyRequest):
    keys = _get_unique_keys(
        "CHAT_GEMINI_API_KEY",
        "GEMINI_CHAT_KEY",
        "SCANNER_GEMINI_API_KEY_ALT",
        "SCANNER_GEMINI_API_KEY",
    )
    if not keys:
        raise HTTPException(status_code=500, detail="Chat Gemini API key is not configured on the server.")

    body: Dict[str, Any] = {"contents": request.contents}
    if request.generationConfig:
        body["generationConfig"] = request.generationConfig

    reply = await _call_gemini_models(keys, body, "AI assistant model unavailable. Please try later.")
    return {"reply": reply}

offline_model = None
offline_classes = {}

@router.on_event("startup")
def load_offline_model():
    global offline_model, offline_classes
    try:
        from ultralytics import YOLO
        
        # Paths
        base_dir = os.path.dirname(os.path.dirname(__file__))
        model_path = os.path.join(base_dir, "models", "best.pt")
        classes_path = os.path.join(base_dir, "models", "classes.txt")
        
        if os.path.exists(model_path):
            print("Loading Offline YOLOv8 Model into memory...")
            offline_model = YOLO(model_path)
            
            if os.path.exists(classes_path):
                with open(classes_path, "r") as f:
                    offline_classes = {i: line.strip() for i, line in enumerate(f.readlines())}
                print(f"Offline AI Model loaded successfully with {len(offline_classes)} classes.")
            else:
                print(f"Warning: {classes_path} not found.")
        else:
            print(f"Warning: Offline model not found at {model_path}. Fallback will be unavailable.")
            
    except ImportError:
        print("Warning: Ultralytics or required AI libraries are not installed. Offline fallback disabled.")
    except Exception as e:
        print(f"Failed to load Offline AI Model: {e}")

class DetectOfflineRequest(BaseModel):
    image_base64: str

@router.post("/detect-offline")
async def detect_offline(request: DetectOfflineRequest):
    global offline_model, offline_classes
    
    if offline_model is None:
        print("[LOG: Offline Model Failure] Model not loaded.")
        raise HTTPException(status_code=503, detail="Offline AI model is currently unavailable.")
        
    try:
        import numpy as np
        import cv2
        # Decode base64 string
        img_data = base64.b64decode(request.image_base64)
        nparr = np.frombuffer(img_data, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        
        if img is None:
            print("[LOG: Offline Model Failure] Invalid image data.")
            raise HTTPException(status_code=400, detail="Invalid image data.")
            
        # Run YOLO prediction
        results = offline_model(img, verbose=False) # type: ignore
        top1_idx = int(results[0].probs.top1) # type: ignore
        confidence = float(results[0].probs.top1conf) * 100  # type: ignore
        
        predicted_name = offline_classes.get(top1_idx, "Unknown Food")
        
        print(f"[LOG: Offline Model Prediction] {predicted_name} ({confidence:.2f}%)")
        
        return {
            "food_name": predicted_name,
            "confidence": confidence,
            "source": "offline_ai"
        }
        
    except Exception as e:
        print(f"[LOG: Offline Model Failure] Error processing image: {e}")
        raise HTTPException(status_code=500, detail="Error processing image for offline detection.")
