from django.core.cache import cache
from django.db.models import Count, Exists, Max, OuterRef, Sum
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_view
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
import hashlib

from .models import Review, ReviewLike
from .serializers import ReviewCreateSerializer, ReviewLikeStateSerializer, ReviewSerializer


USER_TAG = "User API"

REVIEWS_LIST_CACHE_TTL = 120  # detik; key fingerprint bikin cache "rilis" sendiri saat data berubah
# ponytail: TTL cuma jaring pengaman untuk edit teks ulasan via update() atau perubahan
# nama/avatar profil user tanpa sentuh row Review. Upgrade path: Redis + invalidasi sinyal.


def _reviews_list_cache_key(user):
    reviews_fp = Review.objects.filter(is_approved=True, is_hidden=False).aggregate(
        c=Count('id'), mi=Max('id'), mu=Max('updated_at'), uu=Max('user__updated_at'), r=Sum('rating'))
    likes_fp = ReviewLike.objects.aggregate(c=Count('id'), mi=Max('id'))
    uid = user.pk if getattr(user, 'is_authenticated', False) else 0
    raw = '|'.join((str(uid), str(reviews_fp), str(likes_fp)))
    return f'reviews_list:{uid}:{hashlib.md5(raw.encode()).hexdigest()}'


@extend_schema_view(
    list=extend_schema(tags=[USER_TAG], responses={200: OpenApiResponse(description="List ulasan")}),
    retrieve=extend_schema(tags=[USER_TAG], responses={200: OpenApiResponse(description="Detail ulasan")}),
    create=extend_schema(
        tags=[USER_TAG],
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Isi ulasan (min 3, maks 2000 karakter)",
                        "example": "Pelayanan sangat cepat, proses deposit lancar!",
                    },
                    "rating": {
                        "type": "integer",
                        "description": "Rating bintang 1-5 (wajib)",
                        "minimum": 1,
                        "maximum": 5,
                        "example": 5,
                    },
                    "images": {
                        "type": "array",
                        "description": "Wajib upload 1-5 gambar/screenshot (JPG/PNG/WEBP, maks 1MB per file)",
                        "items": {"type": "string", "format": "binary"},
                    },
                },
                "required": ["text", "rating", "images"],
            }
        },
        responses={201: ReviewSerializer},
    ),
)
class ReviewViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, viewsets.GenericViewSet
):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]
    pagination_class = None

    def get_throttles(self):
        if self.action == "create":
            self.throttle_scope = "reviews_create"
        elif self.action == "like":
            self.throttle_scope = "reviews_like"
        return super().get_throttles()

    def get_permissions(self):
        if self.action in {"list", "retrieve"}:
            return [AllowAny()]
        return [IsAuthenticated()]

    def get_queryset(self):
        user = getattr(self.request, "user", None)
        base = (
            Review.objects.filter(is_approved=True, is_hidden=False)
            .select_related("user")
            .prefetch_related("images")
            .order_by("-id")
        )
        if user and getattr(user, "is_authenticated", False):
            return base.annotate(
                likes_count=Count("likes", distinct=True),
                is_liked=Exists(
                    ReviewLike.objects.filter(review=OuterRef("pk"), user_id=user.id)
                ),
            )
        return base.annotate(likes_count=Count("likes", distinct=True), is_liked=Exists(ReviewLike.objects.none()))

    def get_serializer_class(self):
        if self.action == "create":
            return ReviewCreateSerializer
        return ReviewSerializer

    def list(self, request, *args, **kwargs):
        cache_key = _reviews_list_cache_key(request.user)
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached, status=status.HTTP_200_OK)
        qs = self.get_queryset()[:5]
        serializer = self.get_serializer(qs, many=True)
        payload = serializer.data
        cache.set(cache_key, payload, REVIEWS_LIST_CACHE_TTL)
        return Response(payload, status=status.HTTP_200_OK)

    @extend_schema(tags=[USER_TAG], responses={200: ReviewLikeStateSerializer})
    @action(detail=True, methods=["post", "delete"], url_path="like")
    def like(self, request, pk=None):
        review = self.get_object()

        if request.method.lower() == "post":
            ReviewLike.objects.get_or_create(review=review, user=request.user)
            liked = True
        else:
            ReviewLike.objects.filter(review=review, user=request.user).delete()
            liked = False

        likes_count = ReviewLike.objects.filter(review=review).count()
        return Response({"liked": liked, "likes_count": likes_count}, status=status.HTTP_200_OK)
