VERSION = "8.0.1"

# Fixed by the image build. A backup or a site setting cannot select a vector space.
ENTRY8 = False
ENTRY8_DOOR = False
FACE_VECTOR_SIZE = 256 if ENTRY8 else 512
