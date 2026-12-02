"""One fixed read-only boolean for the unprivileged service DB role.

It exposes neither the maintenance journal nor a management action. A minimal
database owner installs it; business OAuth and runtime SQL cannot replace it.
The separate private journal remains inaccessible to the runtime role.
"""
import psycopg


BODY='''
BEGIN
    IF pg_catalog.to_regclass('siteos_business_control.maintenance') IS NULL THEN
        RETURN true;
    END IF;
    RETURN NOT EXISTS (SELECT 1 FROM siteos_business_control.maintenance
        WHERE restored_release IS NULL);
END;
'''
MARKER='siteos.conversations.business_admission.v1'


def ensure_admission(connection,*,create):
    if (not isinstance(connection,psycopg.Connection) or connection.closed
            or connection.autocommit is not True or type(create) is not bool):
        raise ValueError('业务准入需要原PG所有者会话。')
    owner=connection.execute('''SELECT pg_get_userbyid(d.datdba)=current_user,
        r.rolsuper,r.rolcreatedb,r.rolcreaterole,r.rolreplication,r.rolbypassrls
        FROM pg_database d JOIN pg_roles r ON r.rolname=current_user WHERE d.datname=current_database()''').fetchone()
    if owner!=(True,False,False,False,False,False):raise ValueError('业务准入只能由最小权限数据库所有者维护。')
    with connection.transaction():
        rows=connection.execute('''SELECT p.oid,pg_get_userbyid(p.proowner)=current_user,p.prokind,
            p.pronargs,p.proargtypes::text,p.prorettype='boolean'::regtype,p.proretset,
            p.prosecdef,p.proisstrict,p.provolatile,p.proparallel,p.proleakproof,l.lanname,
            p.proconfig,p.prosrc,obj_description(p.oid,'pg_proc'),p.pronargdefaults,p.provariadic,p.prosupport::oid,
            p.proallargtypes IS NULL,p.proargmodes IS NULL,p.proargnames IS NULL
            FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            JOIN pg_language l ON l.oid=p.prolang
            WHERE n.nspname='public' AND p.proname='siteos_conversation_admission' ''').fetchall()
        if not rows and create:
            # BODY and identifiers are fixed signed source, never input values.
            connection.execute('''CREATE FUNCTION public.siteos_conversation_admission() RETURNS boolean
                LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $siteos$'''+BODY+'$siteos$')
            connection.execute('REVOKE ALL ON FUNCTION public.siteos_conversation_admission() FROM PUBLIC')
            connection.execute('GRANT EXECUTE ON FUNCTION public.siteos_conversation_admission() TO PUBLIC')
            connection.execute("COMMENT ON FUNCTION public.siteos_conversation_admission() IS 'siteos.conversations.business_admission.v1'")
            return ensure_admission(connection,create=False)
        expected=(True,'f',0,'',True,False,True,False,'s','u',False,'plpgsql',
            ['search_path=pg_catalog'],BODY,MARKER,0,0,0,True,True,True)
        if len(rows)!=1 or rows[0][1:]!=expected:
            raise ValueError('业务准入函数的归属、实现或执行范围不匹配；未替换未知函数。')
        unsafe=connection.execute('''SELECT EXISTS(SELECT 1 FROM pg_proc p,
            LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
            WHERE p.oid=%s AND (a.privilege_type<>'EXECUTE'
                OR a.grantee NOT IN (0,p.proowner) OR a.grantee=0 AND a.is_grantable))''',[rows[0][0]]).fetchone()[0]
        public=connection.execute('''SELECT EXISTS(SELECT 1 FROM pg_proc p,
            LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
            WHERE p.oid=%s AND a.grantee=0 AND a.privilege_type='EXECUTE' AND NOT a.is_grantable)''',[rows[0][0]]).fetchone()[0]
        if unsafe or public is not True:raise ValueError('业务准入函数权限不匹配。')
