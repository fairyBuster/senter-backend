from rest_framework import viewsets
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from django.core.cache import cache
from django.db.models import Count, Max
from drf_spectacular.utils import extend_schema_view, extend_schema, OpenApiResponse
import hashlib

from .models import News, NewsCategory
from .serializers import NewsSerializer, NewsCategorySerializer

USER_TAG = "User API"
ADMIN_TAG = "Admin API"

NEWS_LIST_CACHE_TTL = 120  # detik; key fingerprint bikin cache "rilis" sendiri saat data berubah
# Staff bypass cache (scope-nya semua berita termasuk draft). ponytail: TTL cuma jaring pengaman
# untuk perubahan file gambar tanpa simpan row; upgrade path: Redis + invalidasi sinyal.


def _news_cache_fingerprint():
    news_fp = News.objects.aggregate(c=Count('id'), mi=Max('id'), mu=Max('updated_at'))
    cat_fp = list(NewsCategory.objects.order_by('id').values_list('id', 'name', 'slug', 'created_at'))
    return news_fp, cat_fp


@extend_schema_view(
    list=extend_schema(tags=[USER_TAG], responses={200: OpenApiResponse(description='List of published news')}),
    retrieve=extend_schema(tags=[USER_TAG], responses={200: OpenApiResponse(description='News detail')}),
    create=extend_schema(tags=[ADMIN_TAG]),
    update=extend_schema(tags=[ADMIN_TAG]),
    partial_update=extend_schema(tags=[ADMIN_TAG]),
    destroy=extend_schema(tags=[ADMIN_TAG])
)
class NewsViewSet(viewsets.ModelViewSet):
    queryset = News.objects.all()
    serializer_class = NewsSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [AllowAny()]
        return [IsAdminUser()]

    def get_queryset(self):
        qs = super().get_queryset()
        user = getattr(self, 'request', None).user if getattr(self, 'request', None) else None
        if not user or not getattr(user, 'is_staff', False):
            qs = qs.filter(is_published=True)
        category = self.request.query_params.get('category')
        if category:
            qs = qs.filter(category__slug=category)
        return qs.select_related('category')

    def list(self, request, *args, **kwargs):
        """List berita (di-cache; rilis otomatis saat data berubah)"""
        cache_key = None
        if not getattr(request.user, 'is_staff', False):
            news_fp, cat_fp = _news_cache_fingerprint()
            raw = '|'.join((
                (request.query_params.get('category') or '').strip(),
                str(request.query_params.get('page') or ''),
                str(news_fp), str(cat_fp),
            ))
            cache_key = f'news_list:{hashlib.md5(raw.encode()).hexdigest()}'
            cached = cache.get(cache_key)
            if cached is not None:
                return Response(cached)
        response = super().list(request, *args, **kwargs)
        if cache_key is not None:
            cache.set(cache_key, response.data, NEWS_LIST_CACHE_TTL)
        return response


@extend_schema_view(
    list=extend_schema(tags=[USER_TAG], responses={200: OpenApiResponse(description='List of news categories')}),
    retrieve=extend_schema(tags=[USER_TAG], responses={200: OpenApiResponse(description='News category detail')}),
    create=extend_schema(tags=[ADMIN_TAG]),
    update=extend_schema(tags=[ADMIN_TAG]),
    partial_update=extend_schema(tags=[ADMIN_TAG]),
    destroy=extend_schema(tags=[ADMIN_TAG])
)
class NewsCategoryViewSet(viewsets.ModelViewSet):
    queryset = NewsCategory.objects.all()
    serializer_class = NewsCategorySerializer
    lookup_field = 'slug'

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [AllowAny()]
        return [IsAdminUser()]

    def list(self, request, *args, **kwargs):
        """List kategori berita (di-cache; news_count ikut fingerprint berita)"""
        cache_key = None
        if not getattr(request.user, 'is_staff', False):
            news_fp, cat_fp = _news_cache_fingerprint()
            raw = '|'.join((str(request.query_params.get('page') or ''), str(news_fp), str(cat_fp)))
            cache_key = f'news_categories:{hashlib.md5(raw.encode()).hexdigest()}'
            cached = cache.get(cache_key)
            if cached is not None:
                return Response(cached)
        response = super().list(request, *args, **kwargs)
        if cache_key is not None:
            cache.set(cache_key, response.data, NEWS_LIST_CACHE_TTL)
        return response