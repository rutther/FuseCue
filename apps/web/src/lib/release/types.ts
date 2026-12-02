export type RouteSnapshot = {
  id: number;
  locale: string;
  path: string;
  routeType: 'free_page' | 'article_index' | 'article' | 'system';
  status: string;
  title: string;
  metaDescription: string;
  canonicalUrl: string;
  ogTitle: string;
  ogDescription: string;
  ogImageUrl: string;
  robots: string;
  publishedAt: string | null;
};

export type FreePageSnapshot = {
  id: number;
  route: RouteSnapshot;
  templateKey: string;
  title: string;
  summary: string;
  hero: Record<string, unknown>;
  body: {
    sections?: Array<{
      kicker?: string;
      title?: string;
      body?: string;
    }>;
  };
  config: Record<string, unknown>;
};

export type CategorySnapshot = {
  id: number;
  parentId: number | null;
  code: string;
  name: string;
  slug: string;
  description: string;
  seo: Record<string, unknown>;
};

export type ArticleSnapshot = {
  id: number;
  route: RouteSnapshot;
  category: CategorySnapshot | null;
  title: string;
  slug: string;
  excerpt: string;
  bodyMarkdown: string;
  coverImageUrl: string;
  authorName: string;
  publishedAt: string | null;
  readingMinutes: number;
  seo: Record<string, unknown>;
  config: Record<string, unknown>;
  tags: Array<{
    id: number;
    code: string;
    name: string;
    slug: string;
  }>;
};

export type MenuSnapshot = {
  id: number;
  code: string;
  name: string;
  locale: string;
  region: 'header' | 'footer' | 'sidebar';
  sortOrder: number;
  items: Array<{
    id: number;
    parentId: number | null;
    label: string;
    href: string;
    routeId: number | null;
    sortOrder: number;
    config: Record<string, unknown>;
  }>;
};

export type CtaSnapshot = {
  id: number;
  code: string;
  name: string;
  label: string;
  targetUrl: string;
  targetType: string;
  businessGoal: string;
  eventCode: string;
  config: Record<string, unknown>;
};

export type CtaBindingSnapshot = {
  id: number;
  ctaCode: string;
  locale: string | null;
  scopeType: string;
  scopeValue: string;
  position: string;
  priority: number;
  config: Record<string, unknown>;
};

export type ComponentBindingSnapshot = {
  id: number;
  componentCode: string;
  componentName: string;
  componentType: string;
  locale: string | null;
  scopeType: string;
  scopeValue: string;
  region: string;
  priority: number;
  config: Record<string, unknown>;
};

export type AssetSnapshot = {
  id: number;
  type: string;
  title: string;
  originalName: string;
  altText: string;
  caption: string;
  mimeType: string;
  fileExt: string;
  fileSizeBytes: number;
  sha256: string;
  publicPath: string;
  config: Record<string, unknown>;
};

export type ThreeDViewProfileSnapshot = {
  id: number;
  code: string;
  name: string;
  purpose: string;
  status: string;
  backgroundColor: string;
  camera: {
    position: { x: number; y: number; z: number };
    target: { x: number; y: number; z: number };
    fov: number;
  };
  showUi: boolean;
  allowInteraction: boolean;
  assetId: number;
  posterAssetId: number | null;
  notes: string;
  config: Record<string, unknown>;
};

export type ThreeDPlacementSnapshot = {
  slotCode: string;
  slotName: string;
  enabled: boolean;
  profile: {
    id: number;
    code: string;
    name: string;
    purpose: string;
    status: string;
    backgroundColor: string;
    camera: {
      position: { x: number; y: number; z: number };
      target: { x: number; y: number; z: number };
      fov: number;
    };
    showUi: boolean;
    allowInteraction: boolean;
    notes: string;
  };
  asset: {
    id: number;
    title: string;
    publicPath: string;
    ext: string;
  };
  viewerUrl: string;
  modelUrl: string;
  posterUrl: string;
};

export type PageRenderContext = {
  locale: string;
  pageType: string;
  path: string;
  categorySlug?: string | null;
  articleSlug?: string | null;
};
