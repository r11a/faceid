VERSION = "8.0.1"

# Fixed by the image build. A backup or a site setting cannot select a vector space.
ENTRY8 = True
ENTRY8_DOOR = True
FACE_VECTOR_SIZE = 256 if ENTRY8 else 512
