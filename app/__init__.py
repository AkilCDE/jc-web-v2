"""
Application factory for JC Icons Management System V2
"""
import os
import logging
from flask import Flask, render_template, url_for
from decimal import Decimal, ROUND_HALF_UP
from app.extensions import db, login_manager, migrate
from app.models.user import User


def setup_logging(app):
    """Configure logging for the application"""
    if not app.debug and not app.testing:
        # Production logging
        if not os.path.exists('logs'):
            os.mkdir('logs')
        
        # Application logger
        file_handler = logging.FileHandler('logs/app.log')
        file_handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]'
        ))
        file_handler.setLevel(logging.INFO)
        app.logger.addHandler(file_handler)
        
        # Security logger
        security_handler = logging.FileHandler('logs/security.log')
        security_handler.setFormatter(logging.Formatter(
            '%(asctime)s [SECURITY] %(levelname)s: %(message)s'
        ))
        security_handler.setLevel(logging.INFO)
        security_logger = logging.getLogger('security')
        security_logger.addHandler(security_handler)
        security_logger.setLevel(logging.INFO)
        app.security_logger = security_logger
        
        app.logger.setLevel(logging.INFO)
        app.logger.info('JC Icons Management System startup')
    else:
        # Development/Testing logging
        app.logger.setLevel(logging.DEBUG)


def create_app(config=None):
    """
    Create and configure the Flask application
    """
    # Get the project root directory (parent of app folder)
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    
    # Create app with correct template and static folder paths
    app = Flask(
        __name__,
        instance_relative_config=True,
        template_folder=os.path.join(project_root, 'templates'),
        static_folder=os.path.join(project_root, 'static')
    )
    
    # Load configuration
    if config is None:
        # Development default
        config = os.environ.get('FLASK_ENV', 'development')
        if config == 'testing':
            from config import TestingConfig
            config = TestingConfig
        elif config == 'production':
            from config import ProductionConfig
            config = ProductionConfig
        else:
            from config import DevelopmentConfig
            config = DevelopmentConfig
    
    # Apply config
    if isinstance(config, str):
        # If config is a string, import it dynamically
        from config import get_config
        config = get_config()
    
    if isinstance(config, dict):
        app.config.from_mapping(config)
    else:
        app.config.from_object(config)

    # Set database URI
    if hasattr(config, 'init_db_uri'):  # type: ignore
        app.config['SQLALCHEMY_DATABASE_URI'] = config.init_db_uri()  # type: ignore
    elif not app.config.get('SQLALCHEMY_DATABASE_URI'):
        # Fallback to development SQLite
        instance_path = os.path.join(project_root, 'instance')
        os.makedirs(instance_path, exist_ok=True)
        db_path = os.path.join(instance_path, 'jc_icons_v2.db')
        app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
    
    # Initialize extensions
    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    login_manager.login_view = 'auth.login'  # type: ignore
    login_manager.login_message = 'Please log in to access this page.'
    login_manager.login_message_category = 'warning'
    
    # User loader for Flask-Login
    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))
    
    # Register blueprints
    from app.blueprints.auth.routes import auth_bp
    from app.blueprints.core.routes import core_bp
    from app.blueprints.repairs.routes import repairs_bp
    from app.blueprints.customers.routes import customers_bp
    from app.blueprints.users.routes import users_bp
    from app.blueprints.reports.routes import reports_bp
    from app.blueprints.admin.routes import admin_bp
    # Ensure inventory blueprint extra routes are imported so new endpoints are registered
    from app.blueprints.inventory import extra_routes  # noqa
    from app.blueprints.inventory.routes import inventory_bp
    from app.blueprints.sales.routes import sales_bp
    
    app.register_blueprint(auth_bp, url_prefix='/auth')
    app.register_blueprint(core_bp, url_prefix='')
    app.register_blueprint(repairs_bp, url_prefix='/repairs')
    app.register_blueprint(customers_bp, url_prefix='/customers')
    app.register_blueprint(users_bp, url_prefix='/users')
    app.register_blueprint(reports_bp, url_prefix='/reports')
    app.register_blueprint(inventory_bp, url_prefix='/inventory')
    app.register_blueprint(sales_bp, url_prefix='/sales')
    app.register_blueprint(admin_bp, url_prefix='/admin')
    
    # Setup logging
    setup_logging(app)
    
    # Add security headers middleware
    @app.after_request
    def set_security_headers(response):
        """Add security headers to all responses"""
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        response.headers['X-XSS-Protection'] = '1; mode=block'
        response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        
        # HSTS (only in production)
        if not app.debug:
            response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
        
        # Content Security Policy
        csp = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' cdn.jsdelivr.net https://fonts.googleapis.com; "
            "img-src 'self' data:; "
            "font-src 'self' cdn.jsdelivr.net https://fonts.gstatic.com; "
            "connect-src 'self' cdn.jsdelivr.net; "
            "frame-ancestors 'none'"
        )
        response.headers['Content-Security-Policy'] = csp
        
        return response
    
    # Trust proxy headers in production
    if not app.debug:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    
    # Template filters
    @app.template_filter('currency')
    def currency_filter(value):
        """Format Decimal as currency string"""
        from app.services.financials import safe_decimal
        value = safe_decimal(value, '0.00')
        return f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,}"
    
    @app.template_filter('datetimeformat')
    def datetimeformat_filter(value, fmt='%Y-%m-%d'):
        """Format date or datetime"""
        from datetime import datetime, date
        if value is None:
            return ''
        if isinstance(value, date) and not isinstance(value, datetime):
            value = datetime.combine(value, datetime.min.time())
        return value.strftime(fmt)

    @app.template_filter('ph_datetimeformat')
    def ph_datetimeformat_filter(value, fmt='%Y-%m-%d %I:%M %p'):
        """Format a UTC naive/aware datetime in Philippines time (UTC+8)."""
        from datetime import datetime, date, timezone, timedelta
        if value is None or value == '':
            return ''
        if isinstance(value, str):
            raw = value.strip()
            try:
                value = datetime.fromisoformat(raw.replace('Z', '+00:00'))
            except ValueError:
                return raw
        if isinstance(value, date) and not isinstance(value, datetime):
            return value.strftime('%Y-%m-%d')
        ph_tz = timezone(timedelta(hours=8))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(ph_tz).strftime(fmt)

    @app.context_processor
    def inject_inventory_counts():
        """Provide low-stock count globally for the nav badge"""
        try:
            from app.models.inventory import Product
            low_count = Product.query.filter(Product.is_active==True, Product.stock_on_hand <= Product.reorder_threshold).count()
        except Exception:
            # If DB not ready or migrations pending, fail gracefully
            low_count = 0
        return dict(inventory_low_count=low_count)

    # Helper used by templates to build page links while preserving existing query args
    @app.context_processor
    def pagination_url_helper():
        from flask import request
        def url_for_page(page):
            args = request.args.to_dict()
            args['page'] = page
            # preserve view args (e.g. blueprint route params)
            try:
                view_args = request.view_args or {}
                endpoint = request.endpoint
                if endpoint:
                    return url_for(endpoint, _external=False, **view_args, **args)
            except Exception:
                # Fallback to path + querystring
                from urllib.parse import urlencode
                qs = urlencode(args)
                return f"{request.path}?{qs}"
        return dict(url_for_page=url_for_page)

    # Inject security context (CSRF token, etc.) into all templates
    from app.services.security import inject_security_context as _inject_security_context
    app.context_processor(_inject_security_context)
    
    # Backwards-compatible fallback route
    @app.route('/sales/bulk-delete', methods=['POST'])
    def _sales_bulk_delete_fallback():
        from flask import request, abort
        try:
            # Import the handler from the sales blueprint if available
            from app.blueprints.sales.routes import bulk_delete_sales
        except Exception as e:
            app.logger.error('Fallback bulk-delete: sales handler not available: %s', e)
            abort(404)

        # Call the blueprint handler directly
        return bulk_delete_sales()
    
    # Register error handlers
    @app.errorhandler(403)
    def forbidden_error(error):
        return render_template('errors/403.html'), 403
    
    @app.errorhandler(404)
    def not_found_error(error):
        return render_template('errors/404.html'), 404
    
    @app.errorhandler(429)
    def rate_limit_error(error):
        return render_template('errors/429.html'), 429
    
    @app.errorhandler(500)
    def internal_error(error):
        db.session.rollback()
        return render_template('errors/500.html'), 500
    
    # Create database tables and initialize settings
    with app.app_context():
        db.create_all()
        initialize_database()
    
    # Initialize background scheduler for automated email reports
    try:
        from app.services.scheduler import init_scheduler
        init_scheduler(app)
    except Exception as e:
        app.logger.warning(f"Failed to initialize email scheduler: {e}")
    
    return app


def initialize_database():
    """
    Initialize database with default settings and admin user if needed
    """
    from app.models.settings import Setting
    from app.models.user import User
    from werkzeug.security import generate_password_hash
    
    # Create default settings if they don't exist
    if not Setting.query.filter_by(key='POS_ENABLED').first():
        db.session.add(Setting(key='POS_ENABLED', value='true', description='Enable Point of Sale module'))  # type: ignore
    
    if not Setting.query.filter_by(key='SALES_CAN_EDIT_INVENTORY').first():
        db.session.add(Setting(key='SALES_CAN_EDIT_INVENTORY', value='true',   # type: ignore
                               description='Allow SALES role to edit inventory'))
    
    if not Setting.query.filter_by(key='TECH_CAN_VIEW_DETAILS').first():
        db.session.add(Setting(key='TECH_CAN_VIEW_DETAILS', value='true',   # type: ignore
                               description='Allow TECH role to view repair and customer details'))
    
    # Ensure the users table has the `company` column before querying it.
    try:
        from sqlalchemy import text
        with db.engine.begin() as conn:
            cols = [row[1] for row in conn.execute(text("PRAGMA table_info('users')")).fetchall()]
            if 'company' not in cols:
                conn.execute(text(
                    "ALTER TABLE users ADD COLUMN company VARCHAR(100) "
                    "DEFAULT 'JC Icons' NOT NULL"
                ))
                print("added missing 'company' column to users table")
    except Exception:
        pass

    # Ensure device table has deposit_paid_at column (used for table queries)
    try:
        from sqlalchemy import text
        with db.engine.begin() as conn:
            device_cols = [row[1] for row in conn.execute(text("PRAGMA table_info('device')")).fetchall()]
            if 'deposit_paid_at' not in device_cols:
                conn.execute(text(
                    "ALTER TABLE device ADD COLUMN deposit_paid_at DATETIME"
                ))
                print("added missing 'deposit_paid_at' column to device table")
    except Exception as e:
        print(f"warning: failed to ensure deposit_paid_at column: {e}")

    try:
        # perform a lightweight query to exercise the column
        db.session.execute(text("SELECT deposit_paid_at FROM device LIMIT 1"))
    except Exception as e:
        from sqlalchemy.exc import OperationalError
        if isinstance(e, OperationalError) and 'deposit_paid_at' in str(e):
            try:
                with db.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE device ADD COLUMN deposit_paid_at DATETIME"))
                    print("added missing 'deposit_paid_at' column to device table (fallback)")
            except Exception as e2:
                print(f"failed fallback add deposit_paid_at: {e2}")
        else:
            raise

    # Create default admin user if no users exist
    try:
        user_count = User.query.count()
    except Exception as e:  
        from sqlalchemy.exc import OperationalError
        if isinstance(e, OperationalError) and 'users.company' in str(e):
            try:
                with db.engine.begin() as conn:
                    conn.execute(text(
                        "ALTER TABLE users ADD COLUMN company VARCHAR(100) "
                        "DEFAULT 'JC Icons' NOT NULL"
                    ))
                    print("migrated missing company column during admin check")
            except Exception as e2:
                print(f"fallback migration error: {e2}")

            try:
                db.session.rollback()
                db.session.close()
            except Exception:
                pass

            user_count = User.query.count()
        else:
            raise

    if user_count == 0:
        admin_password = os.environ.get('ADMIN_PASSWORD', 'admin123')
        admin_user = User(  # type: ignore
            username='admin',
            password_hash=generate_password_hash(admin_password),
            full_name='System Administrator',
            role='ADMIN'
        )
        db.session.add(admin_user)
        print(f"Created default admin user - username: admin, password: {admin_password}")

    # Ensure a default Super Admin account exists if none has been created yet
    try:
        has_super_admin = User.query.filter_by(role='SUPER_ADMIN').first() is not None
        if not has_super_admin and User.query.filter_by(username='superadmin').first() is None:
            super_admin_password = os.environ.get('SUPER_ADMIN_PASSWORD', 'superadmin123')
            super_admin_user = User(  # type: ignore
                username='superadmin',
                password_hash=generate_password_hash(super_admin_password),
                full_name='Super Administrator',
                role='SUPER_ADMIN'
            )
            db.session.add(super_admin_user)
            print(f"Created default super admin user - username: superadmin, password: {super_admin_password}")
    except Exception as e:
        print(f"Failed ensuring default super admin user: {e}")
    
    db.session.commit()

    # Ensure inventory schema (add reorder fields for products if missing)
    try:
        from sqlalchemy import text
        with db.engine.begin() as conn:
            cols = [row[1] for row in conn.execute(text("PRAGMA table_info('product')")).fetchall()]
            if 'reorder_threshold' not in cols:
                conn.execute(text("ALTER TABLE product ADD COLUMN reorder_threshold INTEGER NOT NULL DEFAULT 5"))
            if 'reorder_to' not in cols:
                conn.execute(text("ALTER TABLE product ADD COLUMN reorder_to INTEGER NOT NULL DEFAULT 20"))
    except Exception:
        pass

    ensure_device_columns()


def ensure_device_columns():
    """Ensure required columns exist on the `device` table across SQLite/PostgreSQL/MySQL."""
    from sqlalchemy import inspect, text

    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('device'):
            return
        device_cols = {col['name'] for col in inspector.get_columns('device')}
    except Exception as e:
        logging.warning(f"Failed to inspect device table columns: {e}")
        return

    is_postgres = db.engine.dialect.name == 'postgresql'
    dt_type = 'TIMESTAMP' if is_postgres else 'DATETIME'
    bool_default = 'FALSE' if is_postgres else '0'

    migrations = [
        ('deposit_paid_at', f"ALTER TABLE device ADD COLUMN deposit_paid_at {dt_type}", None),
        ('is_archived', f"ALTER TABLE device ADD COLUMN is_archived BOOLEAN DEFAULT {bool_default} NOT NULL", None),
        (
            'updated_at',
            f"ALTER TABLE device ADD COLUMN updated_at {dt_type}",
            "UPDATE device SET updated_at = created_at WHERE updated_at IS NULL AND created_at IS NOT NULL"
            if 'created_at' in device_cols else None,
        ),
        (
            'released_at',
            f"ALTER TABLE device ADD COLUMN released_at {dt_type}",
            "UPDATE device SET released_at = full_payment_at "
            "WHERE released_at IS NULL AND status = 'Completed' AND full_payment_at IS NOT NULL"
            if 'full_payment_at' in device_cols else None,
        ),
    ]

    for col_name, alter_sql, backfill_sql in migrations:
        if col_name in device_cols:
            continue
        try:
            with db.engine.begin() as conn:
                conn.execute(text(alter_sql))
                if backfill_sql:
                    conn.execute(text(backfill_sql))
            device_cols.add(col_name)
        except Exception as e:
            logging.warning(f"Failed to ensure device.{col_name} column: {e}")