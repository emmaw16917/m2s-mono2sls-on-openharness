"""Compare Immich face results without persisting a second copy of embeddings."""
import math
from local_hybrid_judge import numeric_vector, require, strict_json


def check_faces(actual, original, expected_count, min_score):
    """Check the nested wire contract, including legitimate zero-face images."""
    for result in (actual, original):
        require(isinstance(result, dict) and set(result) == {'imageWidth','imageHeight','facial-recognition'},
                'Unexpected face response fields')
        require(all(type(result[k]) is int and result[k] > 0 for k in ('imageWidth','imageHeight')),
                'Invalid image dimensions')
        faces = result['facial-recognition']
        require(isinstance(faces, list) and len(faces) == expected_count, 'Unexpected face count')
    require(all(actual[k] == original[k] for k in ('imageWidth','imageHeight')), 'Image size changed')
    maximum = score_diff = 0.0
    for a, b in zip(actual['facial-recognition'], original['facial-recognition'], strict=True):
        vectors = []
        for face in (a, b):
            require(isinstance(face, dict) and set(face) == {'boundingBox','embedding','score'}, 'Invalid face')
            box = face['boundingBox']
            require(isinstance(box, dict) and set(box) == {'x1','x2','y1','y2'}
                    and all(type(n) in (int,float) and math.isfinite(n) for n in box.values())
                    and 0 <= box['x1'] < box['x2'] <= actual['imageWidth']
                    and 0 <= box['y1'] < box['y2'] <= actual['imageHeight'], 'Invalid box')
            require(type(face['score']) in (int,float) and min_score <= face['score'] <= 1, 'Invalid score')
            require(isinstance(face['embedding'], str), 'Expected a serialized embedding')
            vectors.append(numeric_vector(strict_json(face['embedding']), 512))
        require(a['boundingBox'] == b['boundingBox'], 'Bounding box differs')
        score_diff = max(score_diff, abs(a['score'] - b['score']))
        maximum = max(maximum, max(abs(x-y) for x,y in zip(*vectors,strict=True)))
    require(maximum <= 1e-6 and score_diff <= 1e-6, 'Face score or embedding differs')
    return {'count':expected_count, 'score_max_abs_diff':score_diff if expected_count else None,
            'embedding_max_abs_diff':maximum if expected_count else None}
