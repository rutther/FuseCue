import articlesSnapshot from '../../../release/current/articles/index.json';
import assetsSnapshot from '../../../release/current/assets.json';
import componentsSnapshot from '../../../release/current/components.json';
import ctasSnapshot from '../../../release/current/ctas.json';
import navigationSnapshot from '../../../release/current/navigation.json';
import pagesSnapshot from '../../../release/current/pages.json';
import siteSnapshot from '../../../release/current/site.json';
import type {
  ArticleSnapshot,
  AssetSnapshot,
  ComponentBindingSnapshot,
  CtaBindingSnapshot,
  CtaSnapshot,
  FreePageSnapshot,
  MenuSnapshot,
  PageRenderContext,
  RouteSnapshot,
  ThreeDPlacementSnapshot,
  ThreeDViewProfileSnapshot,
} from './types';

export const site = siteSnapshot.site;

export const freePages = pagesSnapshot.freePages as FreePageSnapshot[];
export const articles = articlesSnapshot.articles as ArticleSnapshot[];
export const categories = articlesSnapshot.categories;
export const menus = navigationSnapshot.menus as MenuSnapshot[];
export const ctas = ctasSnapshot.ctas as CtaSnapshot[];
export const ctaBindings = ctasSnapshot.bindings as CtaBindingSnapshot[];
export const componentBindings = componentsSnapshot.bindings as ComponentBindingSnapshot[];
export const assets = assetsSnapshot.assets as AssetSnapshot[];
export const threeDProfiles = ((assetsSnapshot as Record<string, unknown>).threeDProfiles ?? []) as ThreeDViewProfileSnapshot[];
export const threeDPlacements = ((assetsSnapshot as Record<string, unknown>).threeDPlacements ?? []) as ThreeDPlacementSnapshot[];

export function pathToRouteParam(path: string) {
  return path.replace(/^\/+|\/+$/g, '');
}

export function getDefaultLocale() {
  return site.defaultLocale || 'en';
}

export function getHomePath(locale = getDefaultLocale()) {
  return `/${locale}/`;
}

function findMenu(region: MenuSnapshot['region'], locale: string) {
  return menus.find((menu) => menu.region === region && menu.locale === locale) ?? null;
}

function findFreePageByPath(path: string) {
  return freePages.find((page) => page.route.path === path) ?? null;
}

export function getMenu(region: MenuSnapshot['region'], locale = getDefaultLocale()) {
  return findMenu(region, locale) ?? findMenu(region, getDefaultLocale());
}

export function getHomePage(locale = getDefaultLocale()) {
  const homePath = getHomePath(locale);
  return findFreePageByPath(homePath) ?? findFreePageByPath(getHomePath(getDefaultLocale()));
}

export function getThreeDPlacement(slotCode: string) {
  return threeDPlacements.find((placement) => placement.slotCode === slotCode && placement.enabled) ?? null;
}

export function getFreePageByPath(path: string) {
  return findFreePageByPath(path);
}

export function getArticleByPath(path: string) {
  return articles.find((article) => article.route.path === path) ?? null;
}

function firstMarkdownImage(markdown: string) {
  if (!markdown) return '';

  const markdownImage = markdown.match(/!\[[^\]]*\]\(([^)\s]+)(?:\s+["'][^"']*["'])?\)/);
  if (markdownImage?.[1]) return markdownImage[1].trim();

  const htmlImage = markdown.match(/<img[^>]+src=["']([^"']+)["'][^>]*>/i);
  if (htmlImage?.[1]) return htmlImage[1].trim();

  return '';
}

export function publicLink(value: unknown) {
  if (typeof value !== 'string' || /[\\\s]/.test(value)) return '';
  if (value.startsWith('/') && !value.startsWith('//')) return value;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password ? url.href : '';
  } catch {
    return '';
  }
}

export function getArticleCoverImage(article: ArticleSnapshot) {
  return publicLink(article.coverImageUrl) || publicLink(firstMarkdownImage(article.bodyMarkdown));
}

export function getStaticRouteEntries() {
  const homePaths = new Set((site.locales || []).map((item: { localeCode: string }) => getHomePath(item.localeCode)));
  const pageEntries = freePages
    .filter((page) => !homePaths.has(page.route.path))
    .map((page) => ({
      kind: page.route.routeType,
      path: page.route.path,
      route: page.route,
      page,
      article: null,
    }));

  const articleEntries = articles.map((article) => ({
    kind: 'article',
    path: article.route.path,
    route: article.route,
    page: null,
    article,
  }));

  return [...pageEntries, ...articleEntries];
}

function bindingMatches(binding: CtaBindingSnapshot | ComponentBindingSnapshot, context: PageRenderContext) {
  if (binding.locale && binding.locale !== context.locale) return false;

  if (binding.scopeType === 'global') return true;
  if (binding.scopeType === 'locale') return binding.scopeValue === context.locale;
  if (binding.scopeType === 'page_type') return binding.scopeValue === context.pageType;
  if (binding.scopeType === 'page_path') return binding.scopeValue === context.path;
  if (binding.scopeType === 'category') return binding.scopeValue === context.categorySlug;
  if (binding.scopeType === 'article') return binding.scopeValue === context.articleSlug;

  return false;
}

export function getCtasForContext(context: PageRenderContext, position?: string) {
  const ctasByCode = new Map(ctas.map((cta) => [cta.code, cta]));
  return ctaBindings
    .filter((binding) => (!position || binding.position === position) && bindingMatches(binding, context))
    .sort((a, b) => a.priority - b.priority)
    .map((binding) => ctasByCode.get(binding.ctaCode))
    .filter((cta): cta is CtaSnapshot => Boolean(cta));
}

export function getComponentBindingsForContext(context: PageRenderContext, region?: string) {
  return componentBindings
    .filter((binding) => (!region || binding.region === region) && bindingMatches(binding, context))
    .sort((a, b) => a.priority - b.priority);
}

export function getRouteSeo(route: RouteSnapshot) {
  return {
    title: route.title,
    description: route.metaDescription || `${route.title} | ${site.name}`,
    robots: route.robots || 'index,follow,max-image-preview:large',
  };
}
