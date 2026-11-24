"""Optional Mangum fallback for the Immich ML FastAPI app.

Only use this if the Lambda Web Adapter cannot proxy the base image. The
fallback requires `pip install mangum` in the image and overriding the
function handler to `lambda_handler.handler`.
"""

from mangum import Mangum
from immich_ml.main import app

handler = Mangum(app, lifespan="off")
