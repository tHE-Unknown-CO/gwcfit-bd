"""Refresh trainer notification access after member or trainer changes."""
from alembic import op

revision = "0019_trainer_notification_scope"
down_revision = "0018_notification_delivery"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE FUNCTION pulsefit_member_trainer_access_changed() RETURNS trigger AS $$
        DECLARE recipient uuid;
        BEGIN
            IF OLD.trainer_id IS DISTINCT FROM NEW.trainer_id OR OLD.gym_id IS DISTINCT FROM NEW.gym_id
               OR OLD.is_active IS DISTINCT FROM NEW.is_active THEN
                FOR recipient IN SELECT DISTINCT user_id FROM trainers
                    WHERE user_id IS NOT NULL AND ((id = OLD.trainer_id AND gym_id = OLD.gym_id)
                        OR (id = NEW.trainer_id AND gym_id = NEW.gym_id))
                LOOP
                    PERFORM pg_notify('pulsefit_notifications', recipient::text);
                END LOOP;
            END IF;
            RETURN NULL;
        END; $$ LANGUAGE plpgsql;
        CREATE TRIGGER pulsefit_member_trainer_access_changed
            AFTER UPDATE OF trainer_id, gym_id, is_active ON members
            FOR EACH ROW EXECUTE FUNCTION pulsefit_member_trainer_access_changed();
        CREATE FUNCTION pulsefit_trainer_access_changed() RETURNS trigger AS $$
        BEGIN
            IF OLD.user_id IS DISTINCT FROM NEW.user_id OR OLD.gym_id IS DISTINCT FROM NEW.gym_id
               OR OLD.is_active IS DISTINCT FROM NEW.is_active THEN
                IF OLD.user_id IS NOT NULL THEN PERFORM pg_notify('pulsefit_notifications', OLD.user_id::text); END IF;
                IF NEW.user_id IS NOT NULL AND NEW.user_id IS DISTINCT FROM OLD.user_id THEN
                    PERFORM pg_notify('pulsefit_notifications', NEW.user_id::text);
                END IF;
            END IF;
            RETURN NULL;
        END; $$ LANGUAGE plpgsql;
        CREATE TRIGGER pulsefit_trainer_access_changed
            AFTER UPDATE OF user_id, gym_id, is_active ON trainers
            FOR EACH ROW EXECUTE FUNCTION pulsefit_trainer_access_changed();
        CREATE FUNCTION pulsefit_gym_trainer_access_changed() RETURNS trigger AS $$
        DECLARE recipient uuid;
        BEGIN
            IF OLD.status IS DISTINCT FROM NEW.status OR OLD.is_active IS DISTINCT FROM NEW.is_active THEN
                FOR recipient IN SELECT DISTINCT user_id FROM trainers WHERE gym_id = NEW.id AND user_id IS NOT NULL
                LOOP
                    PERFORM pg_notify('pulsefit_notifications', recipient::text);
                END LOOP;
            END IF;
            RETURN NULL;
        END; $$ LANGUAGE plpgsql;
        CREATE TRIGGER pulsefit_gym_trainer_access_changed
            AFTER UPDATE OF status, is_active ON gyms
            FOR EACH ROW EXECUTE FUNCTION pulsefit_gym_trainer_access_changed();
        CREATE FUNCTION pulsefit_user_access_changed() RETURNS trigger AS $$
        BEGIN
            IF OLD.gym_id IS DISTINCT FROM NEW.gym_id OR OLD.role IS DISTINCT FROM NEW.role
               OR OLD.is_active IS DISTINCT FROM NEW.is_active THEN
                PERFORM pg_notify('pulsefit_notifications', NEW.id::text);
            END IF;
            RETURN NULL;
        END; $$ LANGUAGE plpgsql;
        CREATE TRIGGER pulsefit_user_access_changed
            AFTER UPDATE OF gym_id, role, is_active ON users
            FOR EACH ROW EXECUTE FUNCTION pulsefit_user_access_changed();
    """)


def downgrade():
    op.execute("DROP TRIGGER IF EXISTS pulsefit_user_access_changed ON users")
    op.execute("DROP FUNCTION IF EXISTS pulsefit_user_access_changed()")
    op.execute("DROP TRIGGER IF EXISTS pulsefit_gym_trainer_access_changed ON gyms")
    op.execute("DROP FUNCTION IF EXISTS pulsefit_gym_trainer_access_changed()")
    op.execute("DROP TRIGGER IF EXISTS pulsefit_member_trainer_access_changed ON members")
    op.execute("DROP FUNCTION IF EXISTS pulsefit_member_trainer_access_changed()")
    op.execute("DROP TRIGGER IF EXISTS pulsefit_trainer_access_changed ON trainers")
    op.execute("DROP FUNCTION IF EXISTS pulsefit_trainer_access_changed()")
